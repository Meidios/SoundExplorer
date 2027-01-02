#!/usr/bin/env python3
"""
SoundExplorer — A Soundminer-inspired audio library manager
Platform : Windows (also works on macOS / Linux)
Formats  : WAV (BWF) · FLAC · MP3
Requires : pip install PySide6 soundfile sounddevice numpy mutagen soxr
"""

import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

# Support the repository entry point without installing the src-layout packages.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

if __name__ == "__main__":
    entry_time = time.perf_counter()
    # A frozen CPU worker must enter multiprocessing before creating Qt.
    from multiprocessing import freeze_support

    freeze_support()
    if sys.argv[1:2] == ["--install-update"]:
        from soundexplorer_ui.update_progress import run_helper

        sys.exit(run_helper(sys.argv[2:]))

    from soundexplorer_ui.startup import create_application

    check_offscreen = "--check-offscreen" in sys.argv[1:]
    benchmark = "--benchmark-startup" in sys.argv[1:]
    if check_offscreen or benchmark:
        from soundexplorer_ui.startup import prepare_offscreen_check

        prepare_offscreen_check(sys.argv[1:], native=benchmark)
    app = create_application(sys.argv)
    app_time = time.perf_counter()
    if benchmark:
        app.setProperty("startupBenchmark", True)
    if check_offscreen and app.platformName() != "offscreen":
        sys.exit(2)

import sounddevice as sd
import soundfile as sf
from PySide6.QtCore import (
    QModelIndex,
    QPoint,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    QThread,
    QTimer,
)
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QTabBar,
    QTableWidgetItem,
)

from soundexplorer_core import __version__
from soundexplorer_core.analysis import (
    DETAIL_WAVEFORM_BINS,
    LIST_WAVEFORM_BINS,
    MAIN_FAST_WAVEFORM_BINS,
    PREVIEW_VERSION,
)
from soundexplorer_core.events import AUTO_REGION_VERSION, RegionSettings, TakeSettings
from soundexplorer_core.migration import migrate_legacy_data
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import error_code, library_id, recovery_advice
from soundexplorer_core.storage import (
    AudioDatabase,
    AudioFilters,
    CollectionsDB,
    DBManager,
    SearchHistoryDB,
    is_network_path,
    normalize_path,
)
from soundexplorer_core.studio import Studio
from soundexplorer_services import workers
from soundexplorer_services.player import Player
from soundexplorer_services.preferences import Preferences, authorized_libraries
from soundexplorer_services.waveform_cache import AudioCache, PreviewMemory, WaveformStore
from soundexplorer_services.waveform_jobs import FastWaveformWorker, WaveformWorker
from soundexplorer_services.workers import AnalysisCoordinator, Scanner
from soundexplorer_ui import theme
from soundexplorer_ui.analyzer import AnalyzerDialog
from soundexplorer_ui.audition import AuditionSession
from soundexplorer_ui.batch import run_job
from soundexplorer_ui.builder import build_workspace
from soundexplorer_ui.chrome import ShortcutMenu, WorkspaceWindow, button, describe, menu_section
from soundexplorer_ui.collection_list import collection_menu
from soundexplorer_ui.delivery import export_selection, replace_selected_reaper_items, send_selection
from soundexplorer_ui.dialogs import (
    CollectionPicker,
    ColumnVisibilityDialog,
    LayoutSlotDialog,
    LibraryDialog,
    MetadataEditorDialog,
)
from soundexplorer_ui.discovery import external_reference, similarity_weights
from soundexplorer_ui.i18n import set_language, tr
from soundexplorer_ui.icons import icon, library_job_icon, menu_icon
from soundexplorer_ui.library_work import LibraryWork
from soundexplorer_ui.lifecycle import WorkspaceLifecycle
from soundexplorer_ui.management import annotate
from soundexplorer_ui.randomizer import RandomAudition
from soundexplorer_ui.region_transport import RegionTransport
from soundexplorer_ui.results import (
    COL_ARTIST,
    COL_BRIGHTNESS,
    COL_CATEGORY,
    COL_CATEID,
    COL_CHANNELS,
    COL_COVER,
    COL_DESCRIPTION,
    COL_DURATION,
    COL_FILENAME,
    COL_FORMAT,
    COL_HARMONICITY,
    COL_LIBRARY,
    COL_LOUDNESS,
    COL_MARK,
    COL_NOISINESS,
    COL_RATE,
    COL_SUBCATEGORY,
    COL_WAVEFORM,
    DEFAULT_COL_ORDER,
    DEFAULT_COL_WIDTHS,
    DEFAULT_HIDDEN,
    SORT_FIELDS,
    FileTable,
    FileTableModel,
    TableSelection,
    format_channels,
    format_duration,
    format_time,
)
from soundexplorer_ui.search_controls import FilterDialog, describe_filters
from soundexplorer_ui.search_input import SearchInput
from soundexplorer_ui.search_session import SearchSession
from soundexplorer_ui.settings import SettingsDialog, _build_audio_systems, _resolve_audio_device
from soundexplorer_ui.shortcuts import apply_shortcuts, shortcut_hint
from soundexplorer_ui.spotting import add_picks, show_picks
from soundexplorer_ui.startup import WINDOWS_APP_USER_MODEL_ID, lock_storage
from soundexplorer_ui.tabs import TabState
from soundexplorer_ui.takes import TakeBrowser
from soundexplorer_ui.timeline import timecode
from soundexplorer_ui.ucs import UCSManager
from soundexplorer_ui.waveform import (
    Waveform,
    _waveform_amplitude_for_pixels,
    _waveform_arrays,
    _waveform_channel_arrays,
    _waveform_colors_for_pixels,
)
from soundexplorer_ui.workspace import adapt_workspace, capture_layout, fit_sidebar, restore_layout, restore_sections

if getattr(sys, "frozen", False):
    RESOURCE_DIR = sys._MEIPASS
    APP_DIR = os.path.dirname(sys.executable)
else:
    RESOURCE_DIR = os.path.dirname(os.path.abspath(__file__))
    APP_DIR = RESOURCE_DIR

RUNTIME_PATHS = RuntimePaths.discover(APP_DIR)

preferences = Preferences(RUNTIME_PATHS)
load_config = preferences.load_config
save_config = preferences.save_config
save_layout_slot = preferences.save_layout
load_layout_slot = preferences.load_layout
get_slot_names = preferences.slot_names


def _config_path():
    return str(RUNTIME_PATHS.config_file)


def get_db_dir(cfg):
    d = cfg.get("db_dir", "").strip()
    if d and not os.path.isdir(d):
        raise FileNotFoundError(tr("Configured database directory is unavailable"))
    return d if d else str(RUNTIME_PATHS.data)


def get_transfer_dir(cfg):
    d = cfg.get("transfer_dir", "").strip()
    if d and not os.path.isdir(d):
        raise FileNotFoundError(tr("Configured transfer directory is unavailable"))
    return d if d else str(RUNTIME_PATHS.transfer)


__all__ = [
    "QApplication",
    "WINDOWS_APP_USER_MODEL_ID",
    "sf",
    "sd",
    "threading",
    "AudioDatabase",
    "LIST_WAVEFORM_BINS",
    "workers",
    "FileTableModel",
    "QModelIndex",
    "_build_audio_systems",
    "_waveform_arrays",
    "_waveform_amplitude_for_pixels",
    "_waveform_colors_for_pixels",
    "COL_MARK",
    "COL_FILENAME",
    "COL_WAVEFORM",
    "COL_FORMAT",
    "COL_DURATION",
    "COL_RATE",
    "COL_CHANNELS",
    "COL_LOUDNESS",
    "COL_BRIGHTNESS",
    "COL_HARMONICITY",
    "COL_NOISINESS",
    "COL_ARTIST",
    "COL_DESCRIPTION",
    "COL_CATEGORY",
    "COL_SUBCATEGORY",
    "COL_CATEID",
    "COL_LIBRARY",
    "COL_COVER",
    "MainWindow",
    "FileTable",
    "Player",
    "Scanner",
    "Waveform",
    "AnalysisCoordinator",
    "TabState",
    "SearchInput",
]


class StartupError(RuntimeError):
    """Safe to show directly. Do not include paths or exception payloads."""


class MainWindow(WorkspaceWindow):
    COLS = [
        "Marked",
        "Filename",
        "Waveform",
        "Format",
        "Duration",
        "Rate",
        "Channels",
        "RMS",
        "Brightness",
        "Harmonicity",
        "Noisiness",
        "Artist",
        "Description",
        "Category",
        "SubCategory",
        "CatID",
        "Library",
        "Keywords",
        "Rating",
        "Color",
        "Personal Tags",
        "Library Cover",
    ]

    def __init__(self, *, previous_locks=None):
        super().__init__()
        self.setWindowTitle("SoundExplorer")
        self.resize_default()
        self.setAcceptDrops(True)
        self._load_app_icon()
        self.startup_error = ""
        self._storage_locks = dict(previous_locks or {})
        self._startup_stage = "environment"
        try:
            self._initialize()
        except (OSError, sqlite3.Error, StartupError) as error:
            if hasattr(self, "player"):
                self.player.close()
            if hasattr(self, "_wave_store"):
                self._wave_store.close()
            if hasattr(self, "dbmgr"):
                self.dbmgr.close_path_checks()
            self._close_databases()
            self._unlock_storage(keep=previous_locks)
            logging.error("Startup failed (%s) stage=%s", error_code(error), self._startup_stage)
            self.startup_error = str(error) if isinstance(error, StartupError) else tr(recovery_advice(error))
            QMessageBox.critical(None, tr("SoundExplorer could not start"), self.startup_error)
            self.deleteLater()

    def _lock_storage(self, directory):
        key = Path(directory).resolve()
        if key in self._storage_locks:
            return
        try:
            self._storage_locks[key] = lock_storage(key)
        except BlockingIOError:
            raise StartupError(tr("Another SoundExplorer window is using this database folder. Close it and retry.")) from None

    def _close_databases(self):
        for database in ("db", "coldb", "search_history"):
            if hasattr(self, database):
                getattr(self, database).conn.close()
        if hasattr(self, "dbmgr"):
            self.dbmgr._meta.close()

    def _unlock_storage(self, keep=None):
        for directory, lock in self._storage_locks.items():
            if not keep or directory not in keep:
                lock.unlock()
        self._storage_locks.clear()

    def _initialize(self):
        RUNTIME_PATHS.ensure_writable_directories()
        log_path = RUNTIME_PATHS.logs / "soundexplorer.log"
        logging.basicConfig(
            filename=log_path,
            encoding="utf-8",
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s pid=%(process)d %(message)s",
            force=True,
        )
        logging.info("Workspace startup version=%s", __version__)
        self._startup_stage = "storage_lock"
        self._lock_storage(RUNTIME_PATHS.data)
        self._startup_stage = "migration"
        migration = migrate_legacy_data(RUNTIME_PATHS, logging.getLogger("soundexplorer.migration"))
        if not migration.completed:
            raise StartupError(tr("Data migration stopped. The originals were kept. ") + " ".join(migration.errors))
        self._settings = load_config()
        set_language(self._settings.get("language", "en"))
        self.COLS = [tr(label) for label in type(self).COLS]
        if preferences.config_error:
            raise StartupError(tr("Cannot read soundexplorer_config.json. ") + preferences.config_error)
        if getattr(sys, "frozen", False):
            preferences.apply_release_appearance(self._settings, __version__)
        self._active_storage = dict(self._settings)
        try:
            db_dir = get_db_dir(self._settings)
        except FileNotFoundError:
            raise StartupError(
                tr("Database folder unavailable. Reconnect the drive or check db_dir in soundexplorer_config.json. No default library was opened.")
            ) from None
        if Path(db_dir).resolve() != RUNTIME_PATHS.data.resolve():
            self._startup_stage = "custom_storage_lock"
            self._lock_storage(db_dir)
        self._startup_stage = "catalog"
        self.dbmgr = DBManager(db_dir)
        saved_library = self._settings.get("last_library", "")
        self._lib_name = saved_library if saved_library in self.dbmgr.list_libs() else self.dbmgr.list_libs()[0]
        self.dbmgr.prepare_open(self._lib_name)
        self._startup_stage = "shared_databases"
        self.coldb = CollectionsDB(db_dir)
        self.studio = Studio(self.coldb.conn)
        self.bridge_directory = RUNTIME_PATHS.config.parent / "reaper-v1"
        self.search_history = SearchHistoryDB(db_dir)
        self.ucs_mgr = UCSManager(str(RUNTIME_PATHS.config))
        self.player = Player(self)
        self.player.configure_monitor(replace(self.player.options, match=self._settings.get("match_enabled", False)))
        self._apply_monitor_settings()
        self._slider_held = False
        output_device, self._device_restore_message = _resolve_audio_device(self._settings)
        self.player.set_device(output_device)
        self.player.set_blocksize(self._settings.get("audio_buffer_size", 512))
        self._folder_filter = ""
        self._collection_filter = None
        self._tabs = []
        self._active_tab = None
        self._marked_paths = self.coldb.get_favorites()
        self._filters = AudioFilters()
        self._sort_order = (COL_FILENAME, Qt.AscendingOrder)
        self._filter_token = 0
        self._show_marked_only = False
        self._hidden_cols = set(DEFAULT_HIDDEN)
        self._audio_cache = AudioCache(max_items=256, max_bytes=64 * 1024 * 1024)
        self._analysis_cache = PreviewMemory()
        cache = self._settings.get("cache_dir", "").strip()
        try:
            if cache and not os.path.isdir(cache):
                raise FileNotFoundError(cache)
            self._wave_store = WaveformStore(Path(cache) / "SoundExplorerCache" if cache else RUNTIME_PATHS.cache)
        except OSError:
            if not cache:
                raise
            self._active_storage["cache_dir"] = ""
            self._wave_store = WaveformStore(RUNTIME_PATHS.cache)
            QMessageBox.warning(
                self,
                tr("Cache unavailable"),
                tr("Using the default cache for this session. Reconnect the drive or change the cache folder in Settings."),
            )
        self._wf_workers = []
        self._wf_request_id = 0
        self._fast_wf_workers = []
        self._fast_wf_request_id = 0
        self._prefetch_worker = None
        self._prefetch_restart = False
        self._prefetch_timer = QTimer(self)
        self._prefetch_timer.setSingleShot(True)
        self._prefetch_timer.setInterval(180)
        self._prefetch_timer.timeout.connect(self._start_adjacent_waveform_prefetch)
        self._loaded_fp = ""
        self._lifecycle = WorkspaceLifecycle(self, preferences)
        self._library_activation = QTimer(self, interval=8)
        self._library_activation.timeout.connect(self._poll_library_selection)
        self._folder_token = 0
        build_workspace(self)
        self._results = SearchSession(self)
        self._search = self._results.controller
        self._work = LibraryWork(self)
        self._resume_timer = self._work.resume_timer
        self._audition = AuditionSession(self, self._wave_store)
        self._preview = self._audition.controller
        self.regions = RegionTransport(self.player, self.wav, self.bPlay, self.inp, self._play_from)
        self.takes = TakeBrowser(self)
        self.randomizer = RandomAudition(self)
        self._wire()
        self.volSld.setValue(self._settings.get("volume_percent", 100))
        self._on_volume_changed(self.volSld.value())
        self.bMatch.setChecked(self.player.options.match)
        self._apply_theme()
        self._startup_stage = "open_library"
        self.db = self.dbmgr.open(self._lib_name, startup=True)
        logging.info("Library opened library=%s", library_id(self.db.path))
        self._startup_stage = "restore_workspace"
        self._work.recover()
        self._add_tab(tr("Browse"))
        self._restore_locked_tabs()
        self._update_sidebar()
        self._auto_load_layout()
        self._sync_transfer_dir()
        self.automation = None
        self._configure_automation()
        if self._device_restore_message:
            QTimer.singleShot(0, self, self._show_device_message)
        self._resume_timer.start(250)
        if QApplication.platformName() != "offscreen" and not QApplication.instance().property("startupBenchmark"):
            self.ucs_mgr.start_updates()
            QTimer.singleShot(2500, self, self._check_updates_on_startup)
            if sys.platform == "win32" and getattr(sys, "frozen", False):
                QTimer.singleShot(6000, self, self.updateCapsule.session.cleanup_on_startup)

    def _check_updates_on_startup(self):
        if not self._closing and self._settings.get("auto_check_updates", True):
            self.updateCapsule.session.check_on_startup()

    def _configure_automation(self):
        if self.automation is not None:
            self.automation.configure()
        elif self._settings.get("mcp_enabled") is True:
            from soundexplorer_ui.automation_session import AutomationHub

            self.automation = AutomationHub(self, RUNTIME_PATHS)

    def _load_app_icon(self):
        for fname in ("icon.ico", "icon.png", "icon.svg"):
            path = os.path.join(RESOURCE_DIR, fname)
            if os.path.isfile(path):
                self.setWindowIcon(QIcon(path))
                return

    def _sync_transfer_dir(self):
        try:
            td = get_transfer_dir(self._settings)
        except FileNotFoundError:
            self._active_storage["transfer_dir"] = ""
            self.wav.set_transfer_dir(str(RUNTIME_PATHS.transfer))
            QMessageBox.warning(
                self,
                tr("Transfer Directory Unavailable"),
                tr("Using the default Transfer folder. Reconnect the drive or change the Transfer folder in Settings."),
            )
            return
        os.makedirs(td, exist_ok=True)
        self.wav.set_transfer_dir(td)
        self._active_storage["transfer_dir"] = self._settings.get("transfer_dir", "")

    def _show_device_message(self):
        if not self._closing:
            self.statusBar().showMessage(self._device_restore_message, 8000)

    @property
    def _closing(self):
        return self._lifecycle.closing

    @property
    def _closed(self):
        return self._lifecycle.closed

    @property
    def _io_shutdown(self):
        return self._lifecycle.shutdown

    @property
    def _scanner(self):
        return self._work.scanner

    @property
    def _scan_active(self):
        return self._work.scan_active

    @property
    def _analysis_coordinator(self):
        return self._work.analysis

    @property
    def _recovery_token(self):
        return self._work.recovery_token

    def _resume_interrupted_work(self):
        self._work.resume()

    def _recovery_ready(self, token, roots):
        self._work.recovery_ready(token, roots)

    def _wire(self):
        self.space.bind()
        self.inp.escaped.connect(self._focus_results)
        self.inp.searchCommitted.connect(self._on_search_committed)
        self.wav.playingChanged.connect(lambda active: self.tbl.set_playing_path(self._loaded_fp if active else ""))
        self.tbl.itemSelectionChanged.connect(self._sel)
        self.tbl.doubleClicked.connect(self._dbl)
        self.tbl.filesDropped.connect(self._on_drop)
        self.tbl.arrowNav.connect(self._arrow_preview)
        self.tbl.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tbl.customContextMenuRequested.connect(self._tbl_ctx)
        for table in (self.tbl, self.tbl.frozen):
            header = table.horizontalHeader()
            header.setContextMenuPolicy(Qt.CustomContextMenu)
            header.customContextMenuRequested.connect(lambda pos, h=header: self._column_menu(h, pos))
        self.tbl.dragInitiated.connect(self._on_drag_initiated)
        self.tbl.delivered.connect(self._record_drag)
        self.wav.delivered.connect(self._record_drag)
        self.player.playbackStateChanged.connect(self._record_play)
        self.tbl.transferStatus.connect(lambda message: self.statusBar().showMessage(message, 8000))
        self.tbl.cellClicked.connect(self._on_cell_clicked)
        self.tbl.waveformClicked.connect(self._audition.audition_at)
        self.bPlay.clicked.connect(self._toggle_play)
        self.bStop.clicked.connect(self._stop)
        self.bLoop.toggled.connect(lambda v: setattr(self.player, "loop", v))
        self.bLoop.setContextMenuPolicy(Qt.CustomContextMenu)
        self.bLoop.customContextMenuRequested.connect(self._loop_menu)
        self.volSld.valueChanged.connect(self._on_volume_changed)
        self.spdSld.valueChanged.connect(self._on_speed_changed)
        self.bOnlyMarked.toggled.connect(self._on_marked_filter)
        self.bMgr.clicked.connect(self._open_mgr)
        self.bAddLib.clicked.connect(self._quick_add_lib)
        self.bAddFld.clicked.connect(self._quick_add_folder)
        self.bAddCol.clicked.connect(self._quick_add_collection)
        self.bFilters.clicked.connect(self._edit_filters)
        self.bClearFilters.clicked.connect(self._results.clear_scope)
        self.bClearHist.clicked.connect(self._clear_history)
        self.bSettings.clicked.connect(self._open_settings)
        self.bSaveLayout.clicked.connect(self._layout_menu)
        self.bAnalyzer.clicked.connect(self._open_analyzer)
        self.bToggleInfo.toggled.connect(self._toggle_info_panel)
        self.libList.currentItemChanged.connect(self._sb_lib)
        self.folderTree.itemClicked.connect(self._sb_folder)
        self.infoPanel.showLibrary.connect(self._show_in_library)
        self.colList.currentItemChanged.connect(self._sb_collection)
        self.colList.bind(self.tbl)
        self.colList.filesDropped.connect(self._store_collection_paths)
        self.libList.setContextMenuPolicy(Qt.CustomContextMenu)
        self.libList.customContextMenuRequested.connect(self._lib_ctx)
        self.folderTree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.folderTree.customContextMenuRequested.connect(self._fld_ctx)
        self.colList.setContextMenuPolicy(Qt.CustomContextMenu)
        self.colList.customContextMenuRequested.connect(self._col_ctx)
        self.histList.itemClicked.connect(self._on_hist_clicked)
        self.wav.spot.connect(self._spot)
        self.wav.selectionChanged.connect(self._on_wave_sel)
        self.wav.zoomChanged.connect(self._on_wave_zoom)
        self.wav.dragRequested.connect(self._on_drag_requested)
        self.wav.transferStatus.connect(lambda message: self.statusBar().showMessage(message, 8000))
        self.wav.detailError.connect(lambda message: self.statusBar().showMessage(message, 8000))
        self.zoomSld.valueChanged.connect(self._on_zoom_sld)
        self.player.tick.connect(self._transport_tick)
        self.player.watch_cursor(self._cursor_tick)
        self.player.stopped.connect(self._on_stopped)
        self.player.status.connect(lambda message: self.statusBar().showMessage(message, 8000))
        self.sld.sliderPressed.connect(lambda: setattr(self, "_slider_held", True))
        self.sld.sliderReleased.connect(self._sld_rel)
        self.sld.sliderMoved.connect(self._sld_mov)
        self.sld.actionTriggered.connect(self._slider_action)
        self.tabBar.tabMoved.connect(self._on_tab_moved)
        self.tabBar.currentChanged.connect(self._on_tab_changed)
        self.tabBar.tabCloseRequested.connect(self._on_tab_close)
        self.tabBar.tabRenamed.connect(self._on_tab_renamed)
        self.tabBar.tabDuplicateRequested.connect(self._on_tab_duplicate)
        self.tabBar.tabLockToggled.connect(self._on_tab_lock_toggle)
        self.bNewTab.clicked.connect(lambda: self._add_tab(tr("Browse")))

    # ── Mark ──
    def _focus_results(self):
        (self.space if self.bSpace.isChecked() else self.tbl).setFocus()

    def _on_cell_clicked(self, row, col):
        if col == COL_MARK:
            it = self.tbl.item(row, COL_FILENAME)
            if it:
                path = normalize_path(it.data(Qt.UserRole))
                if path in self._marked_paths:
                    self._marked_paths.discard(path)
                    self.coldb.set_favorite(path, False)
                else:
                    self._marked_paths.add(path)
                    self.coldb.set_favorite(path, True)
                if self._show_marked_only:
                    self.tbl.remove_result(row)
                    self._show_count()
                    self._refresh()
                else:
                    index = self.tbl.model().index(row, COL_MARK)
                    self.tbl.model().dataChanged.emit(index, index, [Qt.DisplayRole, Qt.AccessibleTextRole])

    def _on_marked_filter(self, checked):
        self._show_marked_only = checked
        self._refresh()

    # ── Column Visibility ──
    def _column_menu(self, header, pos):
        menu = QMenu(self)
        menu.setObjectName("contextMenu")
        edit = menu.addAction(menu_icon("columns"), tr("Edit columns…"))
        chosen = menu.exec(header.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if chosen == edit:
            self._open_col_vis()

    def _open_col_vis(self):
        hdr = self.tbl.horizontalHeader()
        base_count = len(self.COLS)
        col_order = [hdr.logicalIndex(vi) for vi in range(base_count)]
        dlg = ColumnVisibilityDialog(self.COLS, {i for i in col_order if self.tbl.isColumnHidden(i)}, col_order, self)
        dlg.pin.setChecked(self.tbl.pin_name)
        dlg.compact.setChecked(self.tbl.compact)
        dlg.auto_library.setChecked(self.tbl.auto_library)
        if dlg.exec() == QDialog.Accepted:
            self.tbl.auto_library = dlg.auto_library.isChecked()
            self.tbl.pin_name = dlg.pin.isChecked()
            self.tbl.compact = dlg.compact.isChecked()
            self.tbl.update_density()
            self._hidden_cols = dlg.get_hidden_base()
            new_order = dlg.get_base_order()
            for vi, li in enumerate(new_order):
                cur_vi = hdr.visualIndex(li)
                if cur_vi != vi:
                    hdr.moveSection(cur_vi, vi)
            for i in range(base_count):
                self.tbl.setColumnHidden(i, i in self._hidden_cols)
            self.tbl._schedule_fit()

    # ── Theme ──
    def _apply_theme(self):
        theme.apply(self)
        enabled = self._settings.get("highlight_matches", True)
        self.tbl.highlight_text = enabled and self._settings.get("highlight_text", True)
        self.tbl.highlight_background = enabled and self._settings.get("highlight_background", True)
        for view in (self.tbl, self.tbl.frozen):
            if view:
                view.viewport().update()
        self._setup_tab_close_buttons()

    def _close_tab_by_button(self):
        btn = self.sender()
        for i in range(self.tabBar.count()):
            if self.tabBar.tabButton(i, QTabBar.RightSide) is btn:
                self._on_tab_close(i)
                return

    def _setup_tab_close_buttons(self):
        for i in range(self.tabBar.count()):
            locked = i < len(self._tabs) and self._tabs[i].locked
            self.tabBar.setTabIcon(i, icon("lock", signal_checked=True) if locked else QIcon())
            btn = self.tabBar.tabButton(i, QTabBar.RightSide)
            if locked or self.tabBar.count() == 1:
                if btn:
                    btn.hide()
                continue
            if not isinstance(btn, QPushButton):
                btn = button("x_mark", tr("Close tab"), 22)
                btn.setIconSize(QSize(14, 14))
                btn.setObjectName("closeTab")
                btn.clicked.connect(self._close_tab_by_button)
                self.tabBar.setTabButton(i, QTabBar.RightSide, btn)
            describe(btn, shortcut_hint(self, tr("Close tab"), "close_tab"))
            btn.setIcon(icon("x_mark", on_accent=theme.signal and i == self.tabBar.currentIndex()))
            btn.show()

    def _toggle_info_panel(self, checked):
        self._inspector_override = checked and self.width() < 1100
        self._settings["show_info_panel"] = checked

    def _show_warning_message(self, message):
        self.feedback.showMessage(tr("Warning · {0}", message), 10000)

    def _open_metadata_editor(self):
        if self.inp.hasFocus():
            return
        paths = self.tbl.get_selected_paths()
        if not paths:
            self._show_warning_message(tr("Select file(s) first, then open Metadata Editor"))
            return
        try:
            dlg = MetadataEditorDialog(
                paths, self.db, self, sources={fp: self.tbl.model().source_for(fp) for fp in paths}
            )
            accepted = dlg.exec() == QDialog.Accepted
            dlg.deleteLater()
            if accepted and dlg.changed:
                self.ucsBrowser.refresh_library()
                self._refresh()
                r = self.tbl.currentRow()
                if r >= 0:
                    it = self.tbl.item(r, COL_FILENAME)
                    fp = it.data(Qt.UserRole) if it else None
                    if fp:
                        self._show_file_info(fp)
        except Exception as e:
            self._show_warning_message(tr("Cannot open Metadata Editor. ") + tr(recovery_advice(e)))

    def _open_analyzer(self):
        if self.inp.hasFocus():
            return
        paths = self.tbl.get_selected_paths()
        if not paths:
            self._show_warning_message(tr("Select an audio file first."))
            return
        if len(paths) > 1:
            self._show_warning_message(tr("Select exactly one audio file to analyze."))
            return
        try:
            bounds = self.wav.timeline.selection if self._loaded_fp == paths[0] else None
            dlg = AnalyzerDialog(paths[0], self, bounds)
            dlg.exec()
            dlg.deleteLater()
        except Exception as e:
            self._show_warning_message(tr("Cannot open Analyzer. ") + tr(recovery_advice(e)))

    def _filter_ucs(self, category, subcategory="", code="", *, current_library=False):
        if self._closing:
            return
        codes = tuple(
            value for sub, value in self.ucs_mgr.subcategories(category)
            if value and (not subcategory or sub == subcategory)
        )
        filters = replace(
            AudioFilters() if current_library else self._filters,
            category=category, subcategory=subcategory, cateid=code, ucs_codes=codes,
        )
        self.inp.dismiss()
        if current_library:
            # The counts describe the entire active library, independent of previous searches.
            with QSignalBlocker(self.inp):
                self.inp.clear()
            self._set_filters(filters, False)
            tab = self._active_tab
            if self._folder_filter or self._collection_filter is not None or tab.library_scope is not None or tab.authorized_only:
                self._set_scope(None)
            else:
                self._update_tab_label()
                self._exit_similarity(ucs=True)
        else:
            self._filters = filters
            self._results.refresh(ucs=True)

    def _open_ucs(self):
        browser = self.ucsBrowser
        if browser.dialog:
            browser.switch(1)
        else:
            self.bToggleInfo.setChecked(True)
            browser.tabs.setCurrentIndex(1)
        browser.search.setFocus()

    # ── Tabs ──
    def _add_tab(
        self,
        label,
        lib_name=None,
        folder_filter="",
        collection_id=None,
        search_text="",
        from_search=False,
        filters=AudioFilters(),
        marked=False,
        selection=None,
        candidates=None,
        custom_label=False,
        authorized_only=False,
        library_scope=None,
        reference=None,
        reference_bounds=None,
        external=False,
        segment_search=False,
    ):
        self._capture_tab()
        ts = TabState(
            lib_name=lib_name or self._lib_name,
            folder_filter=folder_filter,
            collection_id=collection_id,
            authorized_only=authorized_only,
            library_scope=library_scope,
            reference=reference,
            reference_bounds=reference_bounds,
            external_reference=external,
            segment_search=segment_search,
            search_text=search_text,
            filters=filters,
            marked=marked,
            label=label,
            custom_label=custom_label,
        )
        if selection is not None:
            ts.selection = selection
        ts.from_search_history = from_search
        ts.candidates = candidates
        self._tabs.append(ts)
        idx = self.tabBar.addTab(label)
        self._setup_tab_close_buttons()
        self.tabBar.setCurrentIndex(idx)
        return idx

    def _close_current_tab(self):
        idx = self.tabBar.currentIndex()
        (self._on_tab_close(idx) if idx >= 0 else None)

    def _on_tab_close(self, idx):
        if self.tabBar.count() <= 1 or not 0 <= idx < len(self._tabs):
            return
        if self._tabs[idx].locked:
            return
        self._tabs.pop(idx)
        self.tabBar.removeTab(idx)
        self._setup_tab_close_buttons()

    def _on_tab_duplicate(self, idx):
        if 0 <= idx < len(self._tabs):
            self._capture_tab()
            src = self._tabs[idx]
            self._add_tab(
                src.label,
                lib_name=src.lib_name,
                folder_filter=src.folder_filter,
                collection_id=src.collection_id,
                authorized_only=src.authorized_only,
                library_scope=src.library_scope,
                reference=src.reference,
                reference_bounds=src.reference_bounds,
                external=src.external_reference,
                segment_search=src.segment_search,
                search_text=src.search_text,
                selection=src.selection,
                candidates=src.candidates,
                filters=src.filters,
                marked=src.marked,
                custom_label=src.custom_label,
            )

    def _on_tab_lock_toggle(self, idx):
        if 0 <= idx < len(self._tabs):
            ts = self._tabs[idx]
            if ts.candidates is not None:
                self.statusBar().showMessage(
                    tr("Agent candidates are temporary. Save files to a collection to keep them."), 5000
                )
                return
            ts.locked = not ts.locked
            self.tabBar.setTabData(idx, ts.locked)
            self._setup_tab_close_buttons()

    def _restore_locked_tabs(self):
        for t in self._settings.get("locked_tabs", []):
            ts = TabState.restore(t)
            ts.label = ts.label.removeprefix("🔒 ")
            if ts.lib_name not in self.dbmgr.list_libs():
                ts.lib_name = self._lib_name
            self._tabs.append(ts)
            idx = self.tabBar.addTab(ts.label)
            self.tabBar.setTabData(idx, True)
        self._setup_tab_close_buttons()

    def _capture_tab(self):
        tab = self._active_tab
        if tab is not None:
            tab.lib_name = self._lib_name
            tab.folder_filter = self._folder_filter
            tab.collection_id = self._collection_filter
            tab.search_text = self.inp.text()
            tab.filters = self._filters
            tab.marked = self._show_marked_only
            tab.selection = self._results.pending_selection or self.tbl.snapshot()

    def _on_tab_moved(self, source, target):
        self._tabs.insert(target, self._tabs.pop(source))

    def _on_tab_changed(self, idx):
        if not 0 <= idx < len(self._tabs):
            return
        if theme.signal:
            self._setup_tab_close_buttons()
        ts = self._tabs[idx]
        if ts is self._active_tab:
            return
        if self._library_activation.isActive():
            self._sync_lib_ui()
        self._capture_tab()
        changing_library = ts.lib_name != self._lib_name
        if changing_library and not self._open_current_library(ts.lib_name):
            if self._active_tab in self._tabs:
                with QSignalBlocker(self.tabBar):
                    self.tabBar.setCurrentIndex(self._tabs.index(self._active_tab))
            return
        self._active_tab = ts
        self._results.debounce.stop()
        if changing_library:
            self._sync_lib_ui()
            self._work.library_changed()
            # A mixed search can point into another database. Resolve its roots
            # only after the owning database has been opened successfully.
            if ts.selection.reveal and ts.selection.current:
                ts.folder_filter = self._import_root(ts.selection.current)
        self._folder_filter = ts.folder_filter
        self._collection_filter = ts.collection_id
        self._set_filters(ts.filters, ts.marked)
        self.inp.dismiss()
        self.inp.blockSignals(True)
        self.inp.setText(ts.search_text)
        self.inp.blockSignals(False)
        if ts.selection.reveal:
            self._update_tab_label()
        self._refresh(selection=ts.selection, reference=ts.reference)
        self._update_folder_tree()
        self._update_col_list()

    def _on_tab_renamed(self, idx, new_text):
        if 0 <= idx < len(self._tabs):
            ts = self._tabs[idx]
            ts.label = new_text
            ts.custom_label = True

    def _update_tab_label(self):
        idx = self.tabBar.currentIndex()
        if 0 <= idx < len(self._tabs):
            ts = self._tabs[idx]
            if ts.candidates is not None or ts.custom_label:
                return
            q = self.inp.text().strip()
            if q:
                label = tr("Search: {0}", q[:15])
            elif self._collection_filter is not None:
                label = self._lib_name[:18]
                for row in self.coldb.list_collections():
                    if row[0] == self._collection_filter:
                        label = tr("Col: {0}", row[1][:15])
                        break
            elif self._folder_filter:
                label = os.path.basename(self._folder_filter)[:18] or tr("Root")
            else:
                label = self._lib_name[:18]
            self.tabBar.setTabText(idx, label)
            ts.label = label

    _fmt = staticmethod(format_time)
    _fmt_short = staticmethod(format_duration)

    def _mk(self, txt, path=None):
        it = QTableWidgetItem(str(txt))
        it.setFlags(it.flags() & ~Qt.ItemIsEditable)
        if path:
            it.setData(Qt.UserRole, path)
        return it

    @staticmethod
    def _fmt_format(f):
        return {"WAV": "WAV", "FLAC": "FLAC", "MP3": "MP3"}.get(f.upper(), f.upper()) if f else ""

    _fmt_channels = staticmethod(format_channels)

    def _on_volume_changed(self, val):
        self.player.vol = val / 100

    def _on_speed_changed(self, val):
        from soundexplorer_ui.listening import set_speed
        set_speed(self, val / 100)

    def _record_play(self, active):
        if active and self._loaded_fp and not self._closing:
            self.studio.record(tr("Audition"), self._loaded_fp, detail=self._audition.current_take())

    def _record_drag(self, paths, outputs):
        if not self._closing:
            for path, output in zip(paths, outputs):
                self.studio.record(tr("Drag"), path, detail={"output": str(output)})

    def _on_drag_initiated(self):
        if self.player.playing:
            self.regions.cancel()
            self.player.stop()
            self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
            self.wav.set_playing(False)

    def _on_drag_requested(self, s, e):
        self._on_drag_initiated()

    def _apply_monitor_settings(self):
        self.player.configure_monitor(replace(
            self.player.options,
            target=self._settings.get("match_target", -20.0),
            lfe=self._settings.get("include_lfe", False),
        ))

    def _open_settings(self, *, page=None):
        dlg = SettingsDialog(
            self._settings, self, paths=RUNTIME_PATHS, persist=save_config, active=self._active_storage
        )
        if page:
            dlg.nav.setCurrentItem(dlg.nav.findItems(tr(page), Qt.MatchExactly)[0])
        dlg.applied.connect(lambda: self._apply_settings(dlg))
        dlg.exec()
        self._settings["settings_geometry"] = bytes(dlg.saveGeometry().toBase64()).decode("ascii")
        dlg.deleteLater()

    def _apply_settings(self, dlg):
        old_trim = TakeSettings.from_config(self._settings)
        old_region = RegionSettings.from_config(self._settings)
        old_spectral = self._settings.get("enable_spectral_colors", True)
        old_region_enable = self._settings.get("enable_region_detection", True)
        reconnect = any(self._settings.get(k) != v for k, v in dlg.settings.items() if k.startswith("mcp_"))
        self._settings.update(dlg.settings)
        self._work.set_gpu_enabled(self._settings.get("enable_gpu_analysis", True))
        self._apply_monitor_settings()
        apply_shortcuts(self)
        if dlg.language_changed:
            self.statusBar().showMessage(tr("Settings saved. Restart to apply changes."), 6000)
        elif dlg.restart:
            self.statusBar().showMessage(tr("Settings saved. Restart to apply storage changes."), 6000)
        else:
            self.statusBar().showMessage(tr("Settings saved"))
        device, notice = _resolve_audio_device(self._settings)
        if notice and (
            self._settings.get("audio_device_descriptor") or self._settings.get("audio_device") is not None
        ):
            self.statusBar().showMessage(notice, 8000)
        self.player.configure_output(device, self._settings.get("audio_buffer_size", 512))
        self._sync_transfer_dir()
        if reconnect or (
            self._settings.get("mcp_enabled") and not (self.automation and self.automation.server.isListening())
        ):
            self._configure_automation()
        self.progressRow.setVisible(self._settings.get("show_progress_bar", False))
        self._apply_theme()
        # ── Analysis settings changed ──
        new_spectral = self._settings.get("enable_spectral_colors", True)
        new_region_enable = self._settings.get("enable_region_detection", True)
        new_region = RegionSettings.from_config(self._settings)
        changed = old_region_enable != new_region_enable or old_region != new_region
        if old_spectral != new_spectral or changed:
            self._audition.cancel_waveforms()
            self._analysis_cache.clear()
            if changed:
                self.takes.detection_changed()
            if self.player.ok:
                self.wav.reset_analysis()
                self._start_wf_analysis(self._loaded_fp)
        if not changed and old_trim != TakeSettings.from_config(self._settings):
            self.takes.rebuild()

    # ── Layout ──
    def _layout_menu(self):
        m = QMenu(self)
        a_s = m.addAction(tr("Save Layout …"))
        a_l = m.addAction(tr("Load Layout …"))
        a_r = m.addAction(tr("Reset to Default"))
        act = m.exec(self.bSaveLayout.mapToGlobal(QPoint(0, self.bSaveLayout.height())))
        if act == a_s:
            self._save_layout_dialog()
        elif act == a_l:
            self._load_layout_dialog()
        elif act == a_r:
            self._reset_layout()

    def _gather_layout(self):
        return capture_layout(self)

    def _apply_layout(self, data):
        try:
            self._hidden_cols = restore_layout(self, data)
            return True
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError) as error:
            logging.warning("Invalid layout (%s)", error_code(error))
            self.statusBar().showMessage(tr("Could not restore this layout"), 8000)
            return False

    def _save_layout_dialog(self):
        dlg = LayoutSlotDialog("save", self, store=preferences)
        if dlg.exec() == QDialog.Accepted and dlg.chosen_slot is not None:
            data = self._gather_layout()
            name = dlg.nameEdit.text().strip() if hasattr(dlg, "nameEdit") else ""
            data["name"] = name or tr("Layout {0}", dlg.chosen_slot + 1)
            if not save_layout_slot(dlg.chosen_slot, data):
                self.statusBar().showMessage(tr("Could not save layout"), 8000)

    def _load_layout_dialog(self):
        dlg = LayoutSlotDialog("load", self, store=preferences)
        if dlg.exec() == QDialog.Accepted and dlg.chosen_slot is not None:
            self._quick_load_layout(dlg.chosen_slot)

    def _quick_load_layout(self, idx):
        data = load_layout_slot(idx)
        if data and self._apply_layout(data):
            self.statusBar().showMessage(shortcut_hint(self, tr("Layout loaded"), f"layout_{idx + 1}"))

    def _auto_load_layout(self):
        data = load_layout_slot()
        if preferences.layout_error or (data is not None and not self._apply_layout(data)):
            preferences.layout_error = True
            QMessageBox.warning(
                self,
                tr("Layout unavailable"),
                tr("Automatic layout saving is paused. Check soundexplorer_layouts.json or restore a backup, then restart."),
            )

    def _reset_layout(self):
        self.space.restore(False, False)
        hdr = self.tbl.horizontalHeader()
        self.tbl.pin_name = True
        self.tbl.auto_library = True
        self.tbl.auto_description_width = DEFAULT_COL_WIDTHS[COL_DESCRIPTION]
        self.tbl.compact = False
        self.tbl.update_density()
        hdr.setStretchLastSection(False)
        for ci, cw in DEFAULT_COL_WIDTHS.items():
            self.tbl.setColumnHidden(ci, False)
            hdr.resizeSection(ci, cw)
        for vi, li in enumerate(DEFAULT_COL_ORDER):
            cur_vi = hdr.visualIndex(li)
            if cur_vi != vi:
                hdr.moveSection(cur_vi, vi)
        self._hidden_cols = set(DEFAULT_HIDDEN)
        for i in range(self.tbl.columnCount()):
            self.tbl.setColumnHidden(i, i in self._hidden_cols)
        self.tbl._schedule_fit()
        self.bSidebar.setChecked(True)
        self.bToggleInfo.setChecked(True)
        self.hSplit.setSizes([220, 1280])
        self.vSplit.setSizes([480, 294])
        self.centerRightSplit.setSizes([1000, 280])
        self._sidebar_sizes = None
        self._manual_wave_height = False
        self._inspector_override = False
        self._settings["show_info_panel"] = True
        restore_sections(self)
        self.resize_default()
        adapt_workspace(self)
        self._refresh()

    def _sync_wave_tools(self):
        view = self.wav.timeline
        self.bLoopMaker.setEnabled(bool(view.frames and self.wav.isEnabled()))
        self.bZoomRange.setEnabled(bool(view.selection))
        self.bClearRange.setEnabled(bool(view.selection))
        self.bFitAll.setEnabled(view.span < view.frames)
        if view.selection:
            start, end = view.selection
            description = tr("Selected {0} to {1}, {2:,} frames", timecode(start, view.rate), timecode(end, view.rate), end - start)
        else:
            description = tr("No selection") if view.frames else tr("No audio loaded")
        self.wav.setAccessibleDescription(description)

    def _on_wave_zoom(self, f):
        self.zoomSld.set_zoom_factor(f)

    def _on_zoom_sld(self, val):
        self.wav.vzoom = 1.0 + val * 0.1

    # ── Search / History ──
    def _on_search_committed(self, text):
        if not text.strip():
            return
        self._update_tab_label()
        self._refresh(commit=True)

    def _set_scope(self, names):
        tab = self._active_tab
        tab.library_scope = names
        tab.authorized_only = False
        tab.segment_search = False
        tab.reference = None
        tab.reference_bounds = None
        self._folder_filter = ""
        self._filters = replace(self._filters, folder_only=False)
        self._collection_filter = None
        self._results.reference = None
        self._refresh(selection=TableSelection())
        self._update_folder_tree()
        self._update_col_list()
        self._update_tab_label()

    def _databases(self):
        tab = self._active_tab
        scope = tab.library_scope if tab else None
        if self._collection_filter is None and scope is None:
            return (self.db.path,)
        if tab and tab.authorized_only:
            return tuple(authorized_libraries(self._settings, self.dbmgr).values())
        paths = self.dbmgr.library_paths()
        if scope:
            selected = set(scope)
            return tuple(path for name, path in zip(self.dbmgr.list_libs(), paths) if name in selected)
        return paths

    def _edit_filters(self):
        dialog = FilterDialog(self._filters, self)
        self._filter_token += 1
        dialog.token = self._filter_token
        self._search.categories.connect(dialog.load_categories)
        self._search.facets.connect(dialog.load_facets)
        self._search.request_categories(self._databases(), dialog.token)
        if dialog.exec() == QDialog.Accepted:
            self._filters = dialog.values()
            self.inp.setText(dialog.query.text().strip())
            self.inp.dismiss()
            self._refresh()
        dialog.deleteLater()

    def _set_filters(self, filters, marked):
        self._filters = filters
        self._show_marked_only = marked
        with QSignalBlocker(self.bOnlyMarked):
            self.bOnlyMarked.setChecked(marked)

    def _clear_filters(self, include_text=False):
        self._set_filters(AudioFilters(), False)
        self._folder_filter = ""
        self._collection_filter = None
        if include_text:
            self.inp.clear()
        self._update_folder_tree()
        self._update_col_list()
        self._update_tab_label()
        self._refresh()

    def _update_hist_list(self):
        self.histList.clear()
        self.bClearHist.setEnabled(bool(self.search_history.recent(1)))
        self.inp.history = []
        for query, lib, folder, cid, count, ts, raw in self.search_history.recent(20, with_filters=True):
            try:
                data = json.loads(raw or "{}")
            except (ValueError, TypeError):
                data = {}
            filters = AudioFilters.restore(data)
            marked = isinstance(data, dict) and bool(data.get("marked"))
            self.inp.history.append(query)
            stamp = time.strftime("%H:%M", time.localtime(ts))
            item = QListWidgetItem(icon("clock"), f"{query}  ·  {count:,}  ·  {stamp}")
            item.setToolTip("\n".join(filter(None, [query, lib, folder, describe_filters(filters, marked)])))
            item.setData(
                Qt.UserRole,
                dict(
                    query=query, lib_name=lib, folder_filter=folder, collection_id=cid, filters=filters, marked=marked,
                    library_scope=data.get("library_scope") if isinstance(data, dict) else None,
                    authorized_only=isinstance(data, dict) and bool(data.get("authorized_only")),
                ),
            )
            self.histList.addItem(item)
        fit_sidebar(self)

    def _clear_history(self):
        if not self.histList.count():
            return
        answer = QMessageBox.question(
            self,
            tr("Clear search history"),
            tr("Clear search history for all libraries?"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self.search_history.clear()
            self._update_hist_list()

    def _on_hist_clicked(self, item):
        self._restore_history(item.data(Qt.UserRole))

    def _restore_history(self, data):
        if data and data.get("lib_name") and data["lib_name"] not in self.dbmgr.list_libs():
            self.statusBar().showMessage(tr("Search library unavailable · ") + data["lib_name"])
            return
        if data:
            self._add_tab(
                tr("Search: {0}", data.get('query', '')[:15]),
                lib_name=data.get("lib_name", self._lib_name),
                folder_filter=data.get("folder_filter", ""),
                collection_id=data.get("collection_id"),
                search_text=data.get("query", ""),
                from_search=True,
                library_scope=tuple(data["library_scope"]) if data.get("library_scope") is not None else None,
                authorized_only=data.get("authorized_only", False),
                filters=data["filters"],
                marked=data["marked"],
            )

    # ── Library ──
    def _populate_lib_list(self):
        self._library_activation.stop()
        self.libList.blockSignals(True)
        self.libList.clear()
        for n in self.dbmgr.list_libs():
            path = None
            try:
                path = self.dbmgr.library_path(n)
                cnt = self.db.live_count() if n == self._lib_name else self.dbmgr.library_count(n, prepare=True)
                count = f"{cnt:,}"
            except (sqlite3.Error, OSError) as error:
                logging.warning("Cannot read library count (%s)", error_code(error))
                count = tr("Unavailable")
            it = QListWidgetItem(icon("library"), f"  {n}  ({count})")
            it.setData(Qt.UserRole, n)
            it.setData(Qt.UserRole + 1, path)
            self.libList.addItem(it)
            if n == self._lib_name:
                self.libList.setCurrentItem(it)
        self.libList.blockSignals(False)
        fit_sidebar(self)
        self._refresh_library_analysis_indicators()

    def _update_library_count(self, path, count):
        for index in range(self.libList.count()):
            item = self.libList.item(index)
            if item.data(Qt.UserRole + 1) == path:
                item.setText(f"  {item.data(Qt.UserRole)}  ({count:,})")
                break

    @staticmethod
    def _library_analysis_tooltip(name, state):
        if not state:
            return ""
        label = state.get("label") or tr("Background analysis")
        if state["state"] == "scanning":
            label = tr("Scanning · ") + label
        elif state.get("current"):
            label += "\n" + os.path.basename(state["current"])
        return f"{name}\n{label}"

    def _refresh_library_analysis_indicators(self, frame=None):
        if not hasattr(self, "libList") or not hasattr(self, "_work"):
            return
        from soundexplorer_ui.motion import reduced

        frame = self._work._spinner_frame if frame is None else frame
        if reduced(self):
            frame = 3
        for i in range(self.libList.count()):
            item = self.libList.item(i)
            name = item.data(Qt.UserRole)
            state = self._work.analysis_status(item.data(Qt.UserRole + 1))
            if state:
                item.setIcon(library_job_icon(state["state"], frame))
                description = self._library_analysis_tooltip(name, state)
            else:
                item.setIcon(icon("library"))
                description = ""
            item.setToolTip(description)
            item.setData(Qt.AccessibleDescriptionRole, description)

    def _sync_lib_ui(self):
        self._library_activation.stop()
        self.libList.blockSignals(True)
        for i in range(self.libList.count()):
            it = self.libList.item(i)
            if it.data(Qt.UserRole) == self._lib_name:
                self.libList.setCurrentItem(it)
                break
        self.libList.blockSignals(False)

    def _sb_lib(self, cur, _prev):
        self._library_activation.stop()
        name = cur.data(Qt.UserRole) if cur else None
        if not name or name == self._lib_name or self._closing:
            return
        if self.dbmgr.path_check_pending(name):
            # Give an existing local check a chance to finish without blocking
            # Qt. A new sidebar selection supersedes this one immediately.
            self._activation_deadline = time.monotonic() + 0.150
            self._library_activation.start()
            return
        self._switch_lib(name)

    def _poll_library_selection(self):
        current = self.libList.currentItem()
        if current is None or self._closing:
            self._library_activation.stop()
            return
        if time.monotonic() >= self._activation_deadline or not self.dbmgr.path_check_pending(
            current.data(Qt.UserRole)
        ):
            self._finish_library_selection()

    def _finish_library_selection(self):
        # Commands that act on the selected library must never use the old DB.
        if not self._library_activation.isActive():
            return
        self._library_activation.stop()
        current = self.libList.currentItem()
        name = current.data(Qt.UserRole) if current else None
        if name and name != self._lib_name and not self._closing:
            self._switch_lib(name)

    def _open_current_library(self, name=None):
        name = name or self._lib_name
        try:
            replacement = self.dbmgr.open(name)
            if replacement is None:
                raise FileNotFoundError(tr("Unknown library"))
        except (sqlite3.Error, OSError) as error:
            # A failing catalog cannot be queried again just to log its identity.
            logging.error("Cannot open library (%s) stage=open_library selection=%s", error_code(error), library_id(name))
            self._sync_lib_ui()
            self.statusBar().showMessage(tr("Cannot open library. ") + tr(recovery_advice(error)), 15000)
            return False
        self._work.cancel_recovery()
        previous = self.db
        self.db = replacement
        self._lib_name = name
        self.ucsBrowser.refresh_library()
        # Scanners and search jobs own independent connections.
        self.dbmgr.retire(previous)
        return True

    def _switch_lib(self, name):
        if not name or not self._open_current_library(name):
            return False
        if self._active_tab:
            self._active_tab.library_scope = None
            self._active_tab.authorized_only = False
        self._settings["last_library"] = name
        if not save_config(self._settings):
            self.statusBar().showMessage(
                tr("Library opened. Check configuration folder permissions and free space to save settings."), 10000
            )
        self._folder_filter = ""
        self._filters = replace(self._filters, folder_only=False)
        self._collection_filter = None
        self._sync_lib_ui()
        self._refresh()
        self._update_folder_tree()
        self._update_col_list()
        self._update_tab_label()
        self._work.library_changed()
        return True

    def _open_mgr(self):
        self._finish_library_selection()
        dlg = LibraryDialog(self.dbmgr, self._lib_name, self)
        if dlg.exec() == QDialog.Accepted and dlg.chosen != self._lib_name:
            self._switch_lib(dlg.chosen)
        dlg.deleteLater()

    def _sync_library_tabs(self, old, new, *, removed=False):
        for index, tab in enumerate(self._tabs):
            if tab.library_scope and old in tab.library_scope:
                tab.library_scope = tuple(new if n == old else n for n in tab.library_scope if not (removed and n == old)) or None
            if tab.lib_name != old:
                continue
            tab.lib_name = new
            if removed:
                tab.folder_filter = ""
                tab.filters = replace(tab.filters, folder_only=False)
                tab.collection_id = None
                tab.candidates = None
                tab.selection = TableSelection()
            if not tab.custom_label and (tab.label == old[:18] or (removed and not tab.search_text)):
                tab.label = new[:18]
                self.tabBar.setTabText(index, tab.label)
        groups = self._settings.get("library_groups", {})
        for group, names in list(groups.items()):
            updated = [new if n == old else n for n in names if not (removed and n == old)]
            if updated:
                groups[group] = updated
            else:
                del groups[group]
        allowed = self._settings.get("mcp_libraries", [])
        if isinstance(allowed, list) and old in allowed:
            self._settings["mcp_libraries"] = [n for n in allowed if n != old]
            if not removed:
                self._settings["mcp_libraries"].append(new)
            self._configure_automation()
        self._settings["last_library"] = self._lib_name
        self._settings["locked_tabs"] = [tab.serialize() for tab in self._tabs if tab.locked]
        if not save_config(self._settings):
            self._show_warning_message(tr("Library changed. Could not save the workspace."))
        self._populate_lib_list()
        self._update_tab_label()

    def _rename_library(self, old, new):
        if new in self.dbmgr.list_libs():
            QMessageBox.warning(self, tr("Rename"), tr("A library with this name already exists."))
            return False
        self._capture_tab()
        try:
            self.dbmgr.rename(old, new)
        except (sqlite3.Error, OSError) as error:
            QMessageBox.warning(self, tr("Rename library"), tr("Could not rename the library. ") + tr(recovery_advice(error)))
            return False
        if self._lib_name == old:
            self._lib_name = new
        self._sync_library_tabs(old, new)
        return True

    def _delete_library(self, name):
        others = [n for n in self.dbmgr.list_libs() if n != name]
        if not others:
            return False
        if self._work.busy(self.dbmgr.library_path(name)):
            self._show_warning_message(tr("Finish or cancel this library's tasks before removing it."))
            return False
        if (
            QMessageBox.question(
                self,
                tr("Delete library"),
                tr("Delete the library index for “{0}”? Original audio files stay on disk.", name),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return False
        library_path = self.dbmgr.library_path(name)
        self._capture_tab()
        if self._lib_name == name and not self._switch_lib(others[0]):
            return False
        try:
            self.dbmgr.delete(name)
        except (sqlite3.Error, OSError) as error:
            QMessageBox.warning(self, tr("Delete library"), tr("Could not remove the index. ") + tr(recovery_advice(error)))
            return False
        self._work.discard_library(library_path)
        self._sync_library_tabs(name, self._lib_name, removed=True)
        self._refresh()
        return True

    def _quick_add_lib(self):
        name, ok = QInputDialog.getText(self, tr("New Library"), tr("Library name:"))
        if ok and name.strip() and name.strip() not in self.dbmgr.list_libs():
            self.dbmgr.create(name.strip()).conn.close()
            self._switch_lib(name.strip())
            self._populate_lib_list()

    def _quick_add_folder(self):
        d = QFileDialog.getExistingDirectory(self, tr("Select folder"))
        if d:
            self._work.add_folder(d)

    def _lib_ctx(self, pos):
        self._finish_library_selection()
        item = self.libList.itemAt(pos)
        if not item:
            return
        name = item.data(Qt.UserRole)
        m = QMenu(self)
        menu_section(m, tr("Library"))
        collection_menu(m, self, source=self.dbmgr.library_path(name))
        a_rf = m.addAction(menu_icon("refresh"), tr("Refresh"))
        a_rn = m.addAction(menu_icon("edit"), tr("Rename"))
        a_d = m.addAction(menu_icon("trash"), tr("Delete"))
        a_d.setEnabled(self.libList.count() > 1)
        act = m.exec(self.libList.mapToGlobal(pos))
        m.deleteLater()
        if act == a_rf:
            if name != self._lib_name and not self._switch_lib(name):
                return
            roots = self.db.get_scan_roots()
            (self._start_scan(roots) if roots else None)
        elif act == a_rn:
            nn, ok = QInputDialog.getText(self, tr("Rename"), tr("New name:"), text=name)
            if ok and nn.strip() and nn.strip() != name:
                self._rename_library(name, nn.strip())
        elif act == a_d:
            self._delete_library(name)

    # ── Folder tree ──
    def _update_folder_tree(self):
        self._folder_token += 1
        self.folderTree.begin_refresh(self.db.path)
        self._select_folder_filter()
        self._work.sync_folder_status()
        self._search.request_folders(self.db.path, self._folder_token)

    def _folders_ready(self, token, dc, roots):
        if self._closing or token != self._folder_token:
            return
        if dc is None:
            self.statusBar().showMessage(tr("Could not load library folders"), 5000)
            return
        total = self.folderTree.populate(dc, roots, self._folder_filter)
        self._work.sync_folder_status()
        current = self.libList.currentItem()
        if current and current.data(Qt.UserRole) == self._lib_name:
            current.setText(f"  {self._lib_name}  ({total:,})")

    def _select_folder_filter(self):
        if self._folder_filter:
            self.folderTree.reveal(self._folder_filter)

    def _sb_folder(self, item, _col, *, folder_only=False):
        f = item.data(0, Qt.UserRole)
        if f is not None:
            self._active_tab.library_scope = None
            self._active_tab.authorized_only = False
            self._folder_filter = f
            self._filters = replace(self._filters, folder_only=folder_only and bool(f))
            self._collection_filter = None
            self.colList.blockSignals(True)
            self.colList.clearSelection()
            self.colList.setCurrentItem(None)
            self.colList.blockSignals(False)
            self._refresh()
            self._update_tab_label()

    def _fld_ctx(self, pos):
        item = self.folderTree.itemAt(pos)
        if not item:
            return
        folder = item.data(0, Qt.UserRole)
        if folder:
            m = QMenu(self)
            menu_section(m, tr("Folder"))
            only = m.addAction(menu_icon("folder"), tr("Show files in this folder only"))
            collection_menu(m, self, source=self.db.path, folder=folder)
            a_rf = m.addAction(menu_icon("refresh"), tr("Refresh"))
            a_op = m.addAction(menu_icon("folder_open"), tr("Open in Explorer"))
            roots = {normalize_path(root) for root in self.db.get_scan_roots()}
            is_root = normalize_path(folder) in roots
            menu_section(m, tr("Index"))
            label = tr("Remove scan root…") if is_root else tr("Remove folder from index…")
            a_rm = m.addAction(menu_icon("collection_remove"), label)
            act = m.exec(self.folderTree.mapToGlobal(pos))
            m.deleteLater()
            if act == only:
                self.folderTree.setCurrentItem(item)
                self._sb_folder(item, 0, folder_only=True)
            elif act == a_rf:
                self._start_scan([folder])
            elif act == a_op:
                target = folder if os.path.isdir(folder) else os.path.dirname(folder)
                if os.path.isdir(target):
                    if sys.platform == "win32":
                        os.startfile(target)
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", target])
                    else:
                        subprocess.Popen(["xdg-open", target])
            elif act == a_rm:
                if self._work.scanning(self.db.path):
                    self._show_warning_message(tr("Finish or cancel the current scan before removing folders."))
                    return
                folder = os.path.normpath(folder)
                count = self.db.folder_file_count(folder)
                title = tr("Remove scan root") if is_root else tr("Remove folder from index")
                message = tr("{0}\n\nRemove {1:,} indexed files in this folder and its subfolders?", folder, count)
                message += tr("\nOriginal audio files stay on disk.")
                if not is_root:
                    message += tr("\nRescanning the parent folder can add these files again.")
                if (
                    QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                    != QMessageBox.Yes
                ):
                    return
                try:
                    self.db.remove_scan_root(folder)
                except (sqlite3.Error, OSError) as error:
                    QMessageBox.warning(self, title, tr("Could not remove this folder. ") + tr(recovery_advice(error)))
                    return
                prefix = normalize_path(folder).rstrip(os.sep) + os.sep
                for tab in self._tabs:
                    if (
                        tab.lib_name == self._lib_name
                        and tab.folder_filter
                        and (normalize_path(tab.folder_filter) + os.sep).startswith(prefix)
                    ):
                        tab.folder_filter = ""
                        tab.filters = replace(tab.filters, folder_only=False)
                if self._folder_filter and (normalize_path(self._folder_filter) + os.sep).startswith(prefix):
                    self._folder_filter = ""
                    self._filters = replace(self._filters, folder_only=False)
                self.folderTree.discard_folder(folder, self._folder_filter)
                self._update_tab_label()
                self._refresh()
                self.ucsBrowser.refresh_library()
                self._update_sidebar()
                self.statusBar().showMessage(tr("Removed from index: {0}. Original audio kept.", folder), 6000)

    # ── Collections ──
    def _update_col_list(self):
        self.colList.blockSignals(True)
        self.colList.clear()
        for row in self.coldb.list_collections():
            cid, name = row[0], row[1]
            cnt = self.coldb.get_collection_count(cid)
            it = QListWidgetItem(f"  {name}  ({cnt:,})")
            it.setData(Qt.UserRole, cid)
            self.colList.addItem(it)
            if self._collection_filter == cid:
                self.colList.setCurrentItem(it)
        self.colList.blockSignals(False)
        fit_sidebar(self)

    def _sb_collection(self, cur, _prev):
        if cur:
            cid = cur.data(Qt.UserRole)
            if cid is not None:
                self._active_tab.authorized_only = False
                self._active_tab.library_scope = None
                self._collection_filter = cid
                self._folder_filter = ""
                self._filters = replace(self._filters, folder_only=False)
                self.folderTree.blockSignals(True)
                self.folderTree.clearSelection()
                self.folderTree.setCurrentItem(None)
                self.folderTree.blockSignals(False)
                self._refresh()
                self._update_tab_label()

    def _quick_add_collection(self):
        name, ok = QInputDialog.getText(self, tr("New Collection"), tr("Collection name:"))
        if ok and name.strip():
            self.coldb.create_collection(name.strip())
            self._update_col_list()

    def _col_ctx(self, pos):
        item = self.colList.itemAt(pos)
        if not item:
            return
        cid = item.data(Qt.UserRole)
        m = QMenu(self)
        menu_section(m, tr("Collection"))
        a_ren = m.addAction(menu_icon("edit"), tr("Rename"))
        a_del = m.addAction(menu_icon("trash"), tr("Delete"))
        act = m.exec(self.colList.mapToGlobal(pos))
        m.deleteLater()
        if act == a_ren:
            cols = self.coldb.list_collections()
            old = ""
            for r in cols:
                if r[0] == cid:
                    old = r[1]
                    break
            name, ok = QInputDialog.getText(self, tr("Rename"), tr("New name:"), text=old)
            if ok and name.strip():
                self.coldb.rename_collection(cid, name.strip())
                self._update_col_list()
        elif (
            act == a_del
            and QMessageBox.question(self, tr("Delete"), tr("Delete?"), QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes
        ):
            self.coldb.delete_collection(cid)
            if self._collection_filter == cid:
                self._collection_filter = None
                self._refresh()
            self._update_col_list()

    def _shortcut_add_collection(self):
        if self.inp.hasFocus():
            return
        paths = self.tbl.get_selected_paths()
        (self._add_paths_to_collection(paths) if paths else None)

    def _shortcut_search_by_similarity(self):
        if self.inp.hasFocus():
            return
        paths = self.tbl.get_selected_paths()
        self._search_by_similarity(paths[0] if paths else None)

    def _add_paths_to_collection(self, paths):
        if not paths:
            return
        if not self.coldb.list_collections():
            self._new_collection_for_paths(paths)
            return
        dlg = CollectionPicker(self.coldb, self)
        if dlg.exec() == QDialog.Accepted and dlg.chosen_id is not None:
            self._store_collection_paths(dlg.chosen_id, paths)
        dlg.deleteLater()

    def _new_collection_for_paths(self, paths):
        name, accepted = QInputDialog.getText(self, tr("New Collection"), tr("Collection for {0:,} file(s)", len(paths)))
        if accepted and name.strip():
            self._store_collection_paths(None, paths, new_name=name.strip())

    def _store_collection_paths(self, cid, paths, *, new_name=None):
        if self._closing or not paths:
            return
        try:
            if new_name:
                cid, _ = self.coldb.create_collection(new_name)
            added = self.coldb.add_to_collection(cid, paths)
        except (OSError, sqlite3.Error) as error:
            self._show_warning_message(tr("Cannot add files to collection. ") + tr(recovery_advice(error)))
            return
        self._collection_added(cid, added)

    def _store_collection_scope(self, cid, source, folder):
        if self._closing:
            return
        name = None
        if cid is None:
            name, accepted = QInputDialog.getText(self, tr("New Collection"), tr("Collection name:"))
            if not accepted or not name.strip():
                return
            name = name.strip()
        repository = self.coldb

        def store(worker):
            try:
                result = repository.add_indexed_files(source, folder, cid, name, worker.check)
                return result or (None, 0)
            except InterruptedError:
                raise
            except (OSError, sqlite3.Error) as error:
                raise RuntimeError(tr("Cannot add files to collection. ") + tr(recovery_advice(error))) from error

        result = run_job(self, tr("Add to Collection"), store)
        if result is None or self._closing:
            return
        if result[0] is None:
            self.statusBar().showMessage(tr("No matching files"), 3500)
        else:
            self._collection_added(*result)

    def _collection_added(self, cid, added):
        if added:
            scroll = self.colList.verticalScrollBar().value()
            self._update_col_list()
            self.colList.verticalScrollBar().setValue(scroll)
            self.colList.added(cid)
            if self._collection_filter == cid:
                self._refresh()
        message = tr("Added {0:,} file(s) to collection", added) if added else tr("Already in this collection")
        self.statusBar().showMessage(message, 3500)

    def _tbl_ctx(self, pos):
        paths = self.tbl.get_selected_paths()
        if paths:
            m = ShortcutMenu(self) if theme.signal else QMenu(self)
            m.setProperty("dense", True)
            row = self.tbl.rowAt(pos.y())
            target = self.tbl.model().index(row, COL_FILENAME).data(Qt.UserRole)
            if not target and len(paths) == 1:
                target = paths[0]
            if target:
                menu_section(m, tr("Reference"))
                for slot, reference in self.reference_buttons.items():
                    m.addAction(
                        menu_icon(f"reference_{slot.lower()}"), tr("Set {0}", slot),
                        lambda checked=False, ref=reference: ref.capture(target),
                    )
            menu_section(m, tr("Organize"))
            a_meta = m.addAction(menu_icon("metadata"), tr("Edit Metadata …"))
            m.addAction(menu_icon("ucs"), tr("Personal tags and rating…"), lambda: annotate(self, paths))
            collection_menu(m, self, paths)
            a_rem = None
            if self._collection_filter is not None:
                a_rem = m.addAction(menu_icon("collection_remove"), tr("Remove from Collection"))
            menu_section(m, tr("Clips"))
            m.addAction(
                menu_icon("edit"), shortcut_hint(self, tr("Add clip and edit…"), "edit_clip", menu=True),
                lambda: add_picks(self, True),
            )
            m.addAction(
                menu_icon("clip_add"), shortcut_hint(self, tr("Add clip"), "add_clip", menu=True),
                lambda: add_picks(self),
            )
            m.addAction(menu_icon("clips"), tr("Manage clips…"), lambda: show_picks(self))
            menu_section(m, tr("Output"))
            m.addAction(menu_icon("export"), tr("Export selection…"), lambda: export_selection(self))
            m.addAction(menu_icon("send"), tr("Send to REAPER…"), lambda: send_selection(self))
            m.addAction(menu_icon("compare"), tr("Replace selected REAPER Item…"), lambda: replace_selected_reaper_items(self))
            from soundexplorer_ui.create import open_create_from_table, open_saved_create
            from soundexplorer_ui.creation import can_import, open_variation

            menu_section(m, tr("Create"))
            a_create = m.addAction(menu_icon("variation"), tr("Make variations…"), lambda: open_variation(self))
            a_create.setEnabled(can_import(self, len(paths)))
            recipe = m.addAction(menu_icon("create"), tr("Create layers from selection…"), lambda: open_create_from_table(self))
            recipe.setEnabled(2 <= len(paths) <= 8)
            a_saved_create = m.addAction(menu_icon("folder_open"), tr("Open Create recipe…"), lambda: open_saved_create(self))
            a_saved_create.setEnabled(bool(self.studio.create_recipes()))
            menu_section(m, tr("Similarity search"))
            a_similarity = m.addAction(
                menu_icon("search"), shortcut_hint(self, tr("Search by Similarity"), "similar", menu=True),
            )
            a_all = m.addAction(
                menu_icon("globe"), shortcut_hint(self, tr("Similarity in All Databases"), "similar_all", menu=True),
            )
            a_selection = m.addAction(menu_icon("zoom_range"), tr("Files like selection (all databases)"))
            a_selection.setEnabled(paths == [self._loaded_fp] and bool(self.wav.timeline.selection))
            a_segment_selection = m.addAction(menu_icon("take"), tr("Segments like selection (all databases)"))
            a_segment_selection.setEnabled(paths == [self._loaded_fp] and bool(self.wav.timeline.selection))
            m.addAction(menu_icon("audio_file"), tr("Similar to audio file…"), lambda: external_reference(self))
            m.addAction(menu_icon("adjust"), tr("Similarity weights…"), lambda: similarity_weights(self))
            menu_section(m, tr("Locate"))
            a_explore = m.addAction(menu_icon("folder"), tr("Show in Explorer"))
            a_folder_tree = m.addAction(menu_icon("tree"), tr("Show in Folder Tree"))
            model = self.tbl.model()
            source = model.source_for_row(model.rows[row]) if 0 <= row < len(model.rows) else model.source_for(target)
            a_library = m.addAction(menu_icon("library"), tr("Show in Library"))
            a_library.setEnabled(bool(target and source))
            act = m.exec(self.tbl.viewport().mapToGlobal(pos))
            m.deleteLater()
            if act == a_meta:
                self._open_metadata_editor()
            elif a_rem and act == a_rem:
                self.coldb.remove_from_collection(self._collection_filter, paths)
                self._update_col_list()
                self._refresh()
            elif act == a_similarity:
                self._search_by_similarity(paths[0] if paths else None)
            elif act == a_all:
                self._search_by_similarity(paths[0], all_databases=True)
            elif act == a_selection:
                self._similarity_selection()
            elif act == a_segment_selection:
                self._segment_similarity_selection()
            elif act == a_explore:
                self._explore_file_location(paths[0] if paths else None)
            elif act == a_folder_tree:
                self._show_in_folder_tree(paths[0] if paths else None)
            elif act == a_library:
                self._show_in_library(target, source)

    def _update_sidebar(self):
        self._populate_lib_list()
        self._update_folder_tree()
        self._update_col_list()
        self._update_hist_list()

    def _explore_file_location(self, file_path):
        """用Windows资源管理器定位到指定文件"""
        if not file_path or not os.path.isfile(file_path):
            return

        if sys.platform == "win32":
            # Windows: 使用 explorer /select 命令定位到文件
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(file_path)])
            except Exception:
                # 回退到打开目录
                try:
                    os.startfile(os.path.dirname(file_path))
                except Exception as e2:
                    logging.warning("Cannot open file location (%s)", error_code(e2))
        elif sys.platform == "darwin":
            # macOS: 使用 Finder 定位到文件
            try:
                subprocess.Popen(["open", "-R", file_path])
            except Exception:
                try:
                    subprocess.Popen(["open", os.path.dirname(file_path)])
                except Exception as e2:
                    logging.warning("Cannot open file location (%s)", error_code(e2))
        else:
            # Linux: 打开包含文件的目录
            try:
                subprocess.Popen(["xdg-open", os.path.dirname(file_path)])
            except Exception as e:
                logging.warning("Cannot open file location (%s)", error_code(e))

    def _import_root(self, path):
        # Only registered imports. Inferring roots from every indexed file would
        # block the UI and give individually dropped sounds an arbitrary scope.
        key = normalize_path(path)
        roots = self.db.get_scan_roots(counts={})
        return max(
            (os.path.normpath(root) for root in roots if key.startswith(normalize_path(root).rstrip(os.sep) + os.sep)),
            key=len, default="",
        )

    def _show_in_library(self, path, database=None, *, prefer_list=False):
        if not path:
            return
        model = self.tbl.model()
        listed_source = model.source_for(path)
        database = database or listed_source
        source_key = normalize_path(database) if database else None
        libraries = zip(self.dbmgr.library_paths(), self.dbmgr.list_libs(), strict=True)
        name = next((name for db, name in libraries if normalize_path(db) == source_key), None)
        if not name:
            self.statusBar().showMessage(tr("The source library is unavailable."), 6000)
            return

        self.bList.setChecked(True)
        self._sync_lib_ui()
        tab = self._active_tab
        root = self._import_root(path) if name == self._lib_name else ""
        full_library = (
            name == self._lib_name and tab.library_scope is None and tab.candidates is None
            and not (tab.reference or tab.segment_search or tab.authorized_only or self.inp.text())
            and self._folder_filter == root
            and self._collection_filter is None and not self._show_marked_only and self._filters == AudioFilters()
        )
        selection = TableSelection((path,), path, reveal=True)
        if full_library and root:
            self._select_folder_filter()
        if (prefer_list or full_library) and not tab.segment_search and listed_source and normalize_path(listed_source) == source_key:
            self._results.pending_selection = None
            self.tbl.restore_selection(selection)
            self.tbl.scrollTo(self.tbl.currentIndex(), QAbstractItemView.PositionAtCenter)
            if self.infoPanel.path != path or not self.player.ok:
                self._request_preview(False, 0, restoring=True)
        elif full_library:
            self._refresh(selection=selection)
        else:
            # Preserve the search or collection so the user can go straight back to it.
            index = self._add_tab(name[:18], lib_name=name, folder_filter=root, selection=selection)
            if self._active_tab is not self._tabs[index]:
                self._on_tab_close(index)
        self._focus_results()

    def _show_in_folder_tree(self, file_path):
        if file_path and os.path.isfile(file_path):
            self.folderTree.reveal(os.path.dirname(file_path), nearest=True)

    # ── Search by Similarity ──
    def _similarity_all(self):
        paths = self.tbl.get_selected_paths()
        if paths:
            self._search_by_similarity(paths[0], all_databases=True)
        else:
            self.statusBar().showMessage(tr("Select a reference file first."), 4000)

    def _similarity_selection(self):
        if self._loaded_fp and self.wav.timeline.selection:
            self._search_by_similarity(self._loaded_fp, all_databases=True, bounds=self.wav.timeline.selection)

    def _segment_similarity_selection(self):
        if self._loaded_fp and self.wav.timeline.selection:
            self._search_by_segments(self._loaded_fp, bounds=self.wav.timeline.selection)

    def _search_by_segments(self, selected_file_path, *, bounds=None):
        if not selected_file_path:
            return
        self._add_tab(
            tr("Segments · All"),
            library_scope=(),
            reference=selected_file_path,
            reference_bounds=bounds,
            authorized_only=self._active_tab.authorized_only,
            segment_search=True,
        )

    def _search_by_similarity(self, selected_file_path, *, all_databases=False, bounds=None, external=False):
        if not selected_file_path:
            return
        if all_databases:
            self._add_tab(
                tr("Similar · All"), library_scope=(), reference=selected_file_path,
                reference_bounds=bounds, external=external,
                authorized_only=self._active_tab.authorized_only,
                segment_search=False,
            )
            return
        self._active_tab.segment_search = False
        self._active_tab.reference_bounds = None
        self._active_tab.external_reference = False
        self._refresh(reference=selected_file_path)

    def _sort_changed(self, column, order):
        if column not in SORT_FIELDS:
            header = self.tbl.horizontalHeader()
            with QSignalBlocker(header):
                header.setSortIndicator(*self._sort_order)
            return
        self._sort_order = (column, order)
        if self._filters.relevance:
            self._filters = replace(self._filters, relevance=False)
        self._exit_similarity()

    def _exit_similarity(self, *, ucs=False):
        self._results.reference = None
        self._active_tab.segment_search = False
        self._active_tab.reference = None
        self._active_tab.reference_bounds = None
        self._active_tab.external_reference = False
        self._results.refresh(ucs=ucs)

    def _show_count(self):
        self._results.show_count()

    def _refresh(self, _=None, selection=None, *, reference=None, commit=False):
        self._results.refresh(selection=selection, reference=reference, commit=commit)

    def _search_first_page(self, generation, result):
        self._results.first_page(generation, result)

    def _search_ready(self, generation, result):
        self._results.ready(generation, result)

    # ── Scan ──
    def _on_drop(self, paths):
        self._start_scan(paths)

    def _start_scan(self, roots, *, recovery=False):
        self._work.start_scan(roots, recovery=recovery)

    def _start_background_analysis(self):
        self._work.start_analysis()

    def _queue_analysis_row_refresh(self, path):
        self._work.queue_row(path)

    def _refresh_after_analysis(self):
        self._work.flush_analysis()

    def _waveform_finished(self):
        worker = self.sender()
        if worker in self._wf_workers:
            self._wf_workers.remove(worker)
            if not self._closing:
                self._work.update_pauses()
        elif worker in self._fast_wf_workers:
            self._fast_wf_workers.remove(worker)
        worker.deleteLater()

    # ── Selection / Preview ──
    @property
    def _prepared(self):
        return self._audition.prepared

    def _sel(self):
        self._results.pending_selection = None
        if not self._closing and not self.tbl._arrow_pending:
            self._request_preview(self._settings["auto_play"] and not self.tbl.model().context_press, 0)

    def _dbl(self):
        self._request_preview(True, 0)

    def _arrow_preview(self):
        self._results.pending_selection = None
        self._request_preview(self._settings["auto_play"], 200)

    def _reset_details(self, count=0, message=None):
        self._audition.reset(count, message)

    def _request_preview(self, auto_play, info_delay, *, restoring=False):
        self._audition.request(auto_play, info_delay, restoring=restoring)

    def _preview_ready(self, generation, preview):
        self._audition.ready(generation, preview)

    def _preview_failed(self, generation, message):
        self._audition.failed(generation, message)

    # ── Immediate and adjacent waveform previews ──
    @staticmethod
    def _waveform_bin_count(envelope):
        channels = _waveform_channel_arrays(envelope)
        return len(channels[0][0]) if channels else 0

    def _needs_waveform(self, bins):
        # A legacy summed envelope can have full resolution but no separate L/R lanes.
        return self.wav.n_bins < bins or (self.player._ch == 2 and self.wav.channel_count != 2)

    def _start_fast_waveform(self, fp):
        expected = min(MAIN_FAST_WAVEFORM_BINS, self.player.frames)
        if self.wav.n_bins >= expected:
            return
        if is_network_path(fp):
            return
        self._fast_wf_request_id += 1
        self._audition.schedule_fast(fp, self._fast_wf_request_id)

    def _launch_fast_waveform(self, fp, request_id):
        if self._closing:
            return
        if request_id != self._fast_wf_request_id or fp != self._loaded_fp:
            return
        if (
            is_network_path(fp)
            and self._analysis_coordinator
            and self._analysis_coordinator.isRunning()
            and self._analysis_coordinator.provides_preview(fp)
        ):
            return
        for worker in self._fast_wf_workers:
            if worker.isRunning():
                worker.cancel()
        pause_event = self._work.waveform_io_pause if is_network_path(fp) else None
        worker = FastWaveformWorker(
            [fp], MAIN_FAST_WAVEFORM_BINS, self, pause_event, source=self._audition._loaded_source,
        )
        self._fast_wf_workers.append(worker)
        worker.waveformReady.connect(self._cache_scanned_fast_waveform)
        worker.finished.connect(self._waveform_finished)
        worker.start(QThread.LowPriority)

    def _schedule_adjacent_waveform_prefetch(self):
        if self._prefetch_worker is not None and self._prefetch_worker.isRunning():
            self._prefetch_restart = True
            self._prefetch_worker.cancel()
        self._prefetch_timer.start()

    def _start_adjacent_waveform_prefetch(self):
        if self._closing:
            return
        if self._scanner is not None and self._scanner.isRunning():
            self._prefetch_timer.start(500)
            return
        if any(worker.isRunning() for worker in self._wf_workers):
            self._prefetch_timer.start(180)
            return
        if self._prefetch_worker is not None and self._prefetch_worker.isRunning():
            self._prefetch_restart = True
            return
        row = self.tbl.currentRow()
        rows = self.tbl._file_model.rows
        if row < 0 or row >= len(rows):
            return
        paths = []
        for distance in range(1, 6):
            for position in (row + distance, row - distance):
                if position < 0 or position >= len(rows):
                    continue
                try:
                    path = os.path.normpath(rows[position]["path"])
                except (KeyError, TypeError):
                    continue
                # Never open ten neighbouring NAS files for speculative fast
                # waveforms. Pending analysis already prioritizes visible rows.
                if is_network_path(path):
                    continue
                memory = self._analysis_cache.get(path, {})
                if (
                    self._waveform_bin_count(memory.get("waveform")) > 0
                    or self._waveform_bin_count(memory.get("fast_waveform")) > 0
                ):
                    continue
                paths.append(path)
        if not paths:
            return
        self._prefetch_restart = False
        worker = FastWaveformWorker(
            paths,
            MAIN_FAST_WAVEFORM_BINS,
            self,
            prefetch_source=self._wave_store.uncached_source(self._analysis_settings_signature()),
        )
        self._prefetch_worker = worker
        worker.waveformReady.connect(self._cache_scanned_fast_waveform)
        worker.finished.connect(self._adjacent_prefetch_finished)
        worker.start(QThread.LowPriority)

    def _adjacent_prefetch_finished(self):
        worker = self.sender()
        worker.deleteLater()
        if self._prefetch_worker is not worker:
            return
        self._prefetch_worker = None
        if self._prefetch_restart and not self._closing:
            self._prefetch_restart = False
            self._prefetch_timer.start(50)

    # ── Background waveform analysis ──
    def _start_wf_analysis(self, fp):
        nb = self.wav.n_bins
        if nb <= 0:
            return
        if (
            is_network_path(fp)
            and self._analysis_coordinator
            and self._analysis_coordinator.isRunning()
            and self._analysis_coordinator.provides_preview(fp)
        ):
            return
        expected = min(DETAIL_WAVEFORM_BINS, self.player.frames)
        need_waveform = self._needs_waveform(expected)
        if (
            not need_waveform
            and not self._settings.get("enable_spectral_colors", True)
            and not self.takes.detect
        ):
            return
        analysis_bins = expected if need_waveform else nb
        self._wf_request_id += 1
        delay = 35 if is_network_path(fp) else 150
        self._audition.schedule_detail(delay, fp, analysis_bins, self._wf_request_id, need_waveform)

    def _launch_wf_analysis(self, fp, nb, request_id, need_waveform):
        if self._closing:
            return
        if request_id != self._wf_request_id or fp != self._loaded_fp:
            return
        if (
            is_network_path(fp)
            and self._analysis_coordinator
            and self._analysis_coordinator.isRunning()
            and self._analysis_coordinator.provides_preview(fp)
        ):
            return
        for worker in self._wf_workers:
            if worker.isRunning():
                worker.cancel()
        if is_network_path(fp):
            for worker in self._fast_wf_workers:
                if worker.isRunning():
                    worker.cancel()
        if is_network_path(fp):
            self._work.analysis_io_pause.set()
        pause_event = self._work.waveform_io_pause if is_network_path(fp) else None
        worker = WaveformWorker(
            fp, nb, dict(self._settings, enable_region_detection=self.takes.detect),
            need_waveform, pause_event, source=self._audition._loaded_source,
        )
        self._wf_workers.append(worker)
        worker.waveformReady.connect(self._cache_scanned_waveform)
        if self._settings.get("enable_spectral_colors", True):
            worker.colorsReady.connect(self._on_wf_colors)
        if self.takes.detect:
            worker.regionsReady.connect(self._on_wf_regions)
        worker.finished.connect(self._waveform_finished)
        worker.start(QThread.LowPriority)

    def _accept_waveform(self):
        if self._closing:
            return False
        worker = self.sender()
        if isinstance(worker, Scanner):
            return worker is self._scanner and not worker._stop and worker.db.path == self.db.path
        if isinstance(worker, AnalysisCoordinator):
            return worker is self._analysis_coordinator and not worker._stop and worker.db_path == self.db.path
        if isinstance(worker, FastWaveformWorker):
            return not worker._cancel and (worker is self._prefetch_worker or worker in self._fast_wf_workers)
        return isinstance(worker, WaveformWorker) and not worker._cancel and worker in self._wf_workers

    def _cache_scanned_head(self, fp, data, sr, source=None):
        if self._accept_waveform():
            self._audio_cache.put(fp, data, sr, source=source)

    def _analysis_entry(self, key, source):
        return self._analysis_cache.for_result(key, source, self._loaded_fp, self._audition._loaded_source)

    def _cache_scanned_fast_waveform(self, fp, envelope, source=None):
        if not self._accept_waveform():
            return
        key = os.path.normpath(fp)
        entry = self._analysis_entry(key, source)
        if entry is None or self._waveform_bin_count(entry.get("waveform")) >= self._waveform_bin_count(envelope):
            return
        entry["fast_waveform"] = envelope
        self._queue_waveform_cache_save(key, "fast", envelope, source=source)
        if self._loaded_fp == key and self.wav.n_bins < self._waveform_bin_count(envelope):
            self.wav.set_waveform(envelope)

    def _cache_scanned_waveform(self, fp, envelope, source=None):
        if not self._accept_waveform():
            return
        key = os.path.normpath(fp)
        entry = self._analysis_entry(key, source)
        if entry is None:
            return
        entry["waveform"] = envelope
        entry.pop("fast_waveform", None)
        self._queue_waveform_cache_save(key, "detail", envelope, source=entry.get("_source"))
        if self._loaded_fp == key and self._needs_waveform(self._waveform_bin_count(envelope)):
            self.wav.set_waveform(envelope)

    def _on_wf_colors(self, fp, colors, source=None):
        self._accept_analysis(fp, "colors", colors, source)

    def _on_wf_regions(self, fp, regions, source=None):
        self._accept_analysis(fp, "regions", regions, source)

    def _accept_analysis(self, fp, field, values, source):
        if not self._accept_waveform():
            return
        settings = dict(self.sender()._settings)
        if self.takes.enabled:
            settings["enable_region_detection"] = self._settings.get("enable_region_detection", True)
        if self._analysis_settings_signature(settings) != self._analysis_settings_signature():
            return
        key = os.path.normpath(fp)
        entry = self._analysis_entry(key, source)
        if entry is None:
            return
        entry[field] = values
        if field == "regions" and hasattr(values, "takes"):
            entry["takes"] = values.takes
        if field == "colors":
            entry["full_length_colors"] = True
        if self._loaded_fp == key:
            if field == "regions" and "takes" in entry:
                self.takes.install(entry["takes"])
            else:
                self.wav.set_analysis(**{field: values})
        self._save_analysis_cache(key)

    def _queue_waveform_cache_save(self, key, quality, envelope, *, source=None):
        self._wave_store.save_waveform(key, self._analysis_settings_signature(), quality, envelope, source=source)

    def _save_analysis_cache(self, key):
        self._wave_store.save_analysis(key, self._analysis_settings_signature(), self._analysis_cache[key])

    def _analysis_settings_signature(self, settings=None):
        settings = self._settings if settings is None else settings
        values = (
            PREVIEW_VERSION,
            DETAIL_WAVEFORM_BINS,
            settings.get("enable_spectral_colors", True),
            settings.get("enable_region_detection", True),
            settings.get("region_threshold_db", -80.0),
            settings.get("region_min_gap_ms", 100),
            settings.get("region_min_dur_ms", 50),
            settings.get("region_mode", "silence"),
            AUTO_REGION_VERSION if settings.get("region_auto", True) else False,
        )
        return json.dumps(values, separators=(",", ":"))

    def _show_file_info(self, fp):
        self._audition.refresh_details(fp)

    def _load(self, preview):
        return self._audition.load(preview)

    # ── Region playback ──
    def _loop_menu(self, position):
        from soundexplorer_ui.loop_maker import open_loop_maker

        menu = QMenu(self)
        menu.setObjectName("contextMenu")
        maker = menu.addAction(menu_icon("loop"), tr("Loop Maker…"))
        maker.setEnabled(bool(self.wav.isEnabled() and self._audition.current_take()))
        if menu.exec(self.bLoop.mapToGlobal(position)) == maker:
            open_loop_maker(self)
        menu.deleteLater()

    def _on_wave_sel(self, *_):
        self.regions.cancel()
        self.takes.selection_changed()
        selection = self.wav.timeline.selection
        if selection:
            self.player.set_range(*selection)
        else:
            self.player.clear_range()
        self._on_tick(self.player.pos)

    def _play_from(self, frame=None):
        if not self.player.ok or not self.wav.isEnabled():
            return
        self.regions.cancel()
        selection = self.wav.timeline.selection
        if selection:
            start, end = selection
            self.player.set_range(start, end)
        else:
            start, end = 0, self.player.frames
            self.player.clear_range()
        if frame is None:
            frame = self.player.current_frame
        if not start <= frame < end:
            frame = start
        # A short cached take can finish before play() returns to the GUI.
        self.takes.follow_sequence()
        if self.player.play(frame) is False:
            self.regions.cancel()
            return
        if self.player.playing:
            self.bPlay.set_command("pause", tr("Pause"), tr("Pause playback"))
            self.wav.set_playing(True)
            self._on_tick(self.player.pos)

    def _toggle_play(self):
        if self.takes.waiting or self.takes.random_pending:
            self._stop()
            return
        if self._preview.pending:
            self._preview.autoplay = not self._preview.autoplay
            if not self._preview.autoplay:
                self._stop()
            return
        if not self.player.ok or not self.wav.isEnabled():
            return
        if self.player.playing:
            self.player.pause()
            self.regions.cancel()
            self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
            self.wav.set_playing(False)
        else:
            if (self.wav.auto_regions or self.takes.enabled) and not self.wav.timeline.selection:
                self.regions.start()
            else:
                self._play_from()

    def _space_toggle(self):
        if self.bCreate.isChecked():
            self.createWorkspace.toggle()
            return
        if self._preview.pending or self.takes.waiting or self.takes.random_pending:
            self._toggle_play()
            return
        if self.inp.hasFocus() or not self.player.ok:
            return
        if self.player.playing:
            self._stop()
        else:
            self.regions.start()

    def _stop(self):
        self._preview.autoplay = False
        self.takes.waiting = self.takes.random_pending = False
        self.regions.cancel()
        if not self.wav.timeline.selection:
            self.player.clear_range()
        self.player.stop()
        self.wav.set_playing(False)
        self._on_tick(self.player.pos)
        self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))

    def _spot(self, ratio):
        start, end = self.wav.timeline.selection or (0, self.player.frames)
        self._play_from(max(start, min(end - 1, round(ratio * self.player.frames))))

    def _cursor_tick(self):
        if not self._slider_held and self.player.frames:
            self.wav.set_pos(self.player.current_frame / self.player.frames)

    def _on_tick(self, sec):
        if not self._slider_held and self.player.dur:
            self.wav.set_pos(sec / self.player.dur)
        self._transport_tick(sec)

    def _transport_tick(self, sec):
        if self._slider_held:
            return
        if self.player.dur:
            ratio = sec / self.player.dur
            self.tbl.set_progress(ratio)
            self.sld.setValue(round(ratio * 10000))
        self.lPos.setText(timecode(round(sec * self.player.sr), self.player.sr))

    def _on_stopped(self):
        if self.player.playing:
            return
        self._on_tick(self.player.pos)
        if self.regions.active:
            return
        self.bPlay.set_command("play", tr("Play"), tr("Play (Space)"))
        self.wav.set_playing(False)

    def _slider_action(self, _action):
        if not self._slider_held:
            self._spot(self.sld.sliderPosition() / self.sld.maximum())

    def _sld_rel(self):
        self._slider_held = False
        self._spot(self.sld.sliderPosition() / self.sld.maximum())

    def _sld_mov(self, v):
        self.lPos.setText(timecode(round(v * self.player.frames / 10000), self.player.sr))

    def _is_own_drag(self, e):
        src = e.source()
        return src is not None and src.window() == self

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
                self._start_scan(paths)
                e.acceptProposedAction()
        else:
            e.ignore()

    def mousePressEvent(self, e):
        if self.inp.hasFocus():
            g = self.inp.mapToGlobal(QPoint(0, 0))
            r = QRect(g, self.inp.size())
            if not r.contains(e.globalPos()):
                self._focus_results()
        super().mousePressEvent(e)

    def restore_after_failed_close(self, error):
        # The old audio and search pools have already shut down. Keep their
        # receivers alive until the last outstanding I/O returns.
        # Transfer ownership without a gap in protection. If reopening
        # fails, the old workspace still owns all of its original locks.
        replacement = type(self)(previous_locks=self._storage_locks)
        if replacement.startup_error:
            return
        self._storage_locks.clear()
        self._replacement = replacement
        replacement._lifecycle.previous_shutdown = self._io_shutdown
        replacement.show()
        replacement.statusBar().showMessage(error, 10000)
        self.hide()

    def closeEvent(self, e):
        if self.startup_error or self._lifecycle.can_close():
            super().closeEvent(e)
            if not self.startup_error:
                self._lifecycle.finish_close(e)
                if e.isAccepted():
                    self._close_databases()
                    self._unlock_storage()
        else:
            e.ignore()


# ═══════════════════════════════════════════════════════════════
if __name__ == "__main__":
    imports_time = time.perf_counter()
    for fname in ("icon.ico", "icon.png", "icon.svg"):
        path = os.path.join(RESOURCE_DIR, fname)
        if os.path.isfile(path):
            app.setWindowIcon(QIcon(path))
            break
    win = MainWindow()
    if win.startup_error:
        sys.exit(1)
    if benchmark:
        from soundexplorer_ui.startup import benchmark_workspace

        sys.exit(benchmark_workspace(app, win, entry_time, app_time, imports_time))
    if check_offscreen:
        from soundexplorer_ui.startup import check_workspace

        sys.exit(check_workspace(app, win))
    win.show()
    sys.exit(app.exec())
