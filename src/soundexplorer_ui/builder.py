"""Create the existing workspace and bind window-level commands."""

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_ui.controls import FileSummary
from soundexplorer_ui.delegates import CoverDelegate, MarkDelegate, PercentBarDelegate, WaveformDelegate
from soundexplorer_ui.panels import FileInfoPanel, PositionSlider, SpeedDial, VolumeSlider, ZoomSlider
from soundexplorer_ui.results import (
    COL_BRIGHTNESS,
    COL_COVER,
    COL_FILENAME,
    COL_HARMONICITY,
    COL_MARK,
    COL_NOISINESS,
    COL_WAVEFORM,
    DEFAULT_COL_ORDER,
    DEFAULT_COL_WIDTHS,
    FileTable,
)
from soundexplorer_ui.search_controls import SearchNotice
from soundexplorer_ui.search_help import add_search_help
from soundexplorer_ui.search_input import SearchInput
from soundexplorer_ui.tabs import ClosableTabBar
from soundexplorer_ui.waveform import (
    Waveform,
)

from . import theme
from .chrome import Feedback, TaskRow, TransportButton, VolumeReadout, button, describe, title_bar
from .clip_panel import ClipPanel
from .collection_list import CollectionList
from .discovery import search_scope_button
from .equalizer import Equalizer
from .folders import FolderTree
from .i18n import is_chinese, tr
from .icons import icon
from .listening import SpeedReadout, build_audition, build_speed, random_sound, set_speed
from .local_search import show_local
from .loop_dialog import open_loops
from .motion import panel_transition
from .personal import PersonalFilters, PersonalInfo
from .shortcuts import bind_shortcuts
from .space import SpaceView
from .ucs_browser import UCSBrowser
from .workspace import fit_results_height, fold_section, remember_sidebar


class _ResultCount(QLabel):
    def sizeHint(self):
        # Reserve a stable readout without increasing the minimum window width.
        size = super().sizeHint()
        width = self.fontMetrics().horizontalAdvance(tr("{0:,} files", 999999)) + 2 * self.margin()
        size.setWidth(max(size.width(), width))
        return size


def build_workspace(window):
    root = QWidget()
    window.setCentralWidget(root)
    root.setObjectName("workspace")
    ml = QVBoxLayout(root)
    window.titleBar = title_bar(window)
    ml.addWidget(window.titleBar)
    ml.setContentsMargins(0, 0, 0, 0)
    ml.setSpacing(0)
    window.setMinimumHeight(490)
    window.hSplit = QSplitter(Qt.Horizontal)
    # ── Sidebar ──
    sb = window.sidebar = QWidget()
    sb.setObjectName("sidebar")
    sb.setMinimumWidth(150)
    sb.setMaximumWidth(400)
    sbl = QVBoxLayout(sb)
    sbl.setContentsMargins(0, 0, 0, 0)
    sbl.setSpacing(0)
    window.sbSplit = QSplitter(Qt.Vertical)
    window.sbSplit.setHandleWidth(theme.GAP)
    window.sbSplit.setChildrenCollapsible(False)
    window.sectionButtons = []
    window._sidebar_sizes = None
    window._sidebar_animation = None
    window._inspector_override = False
    window._manual_wave_height = False
    window.sbSplit.splitterMoved.connect(lambda: remember_sidebar(window))
    for section_name, list_attr, plus_fn, hint in [
        (tr("LIBRARIES"), "libList", "bAddLib", tr("New library")),
        (tr("FOLDERS"), "folderTree", "bAddFld", tr("Add folder")),
        (tr("COLLECTIONS"), "colList", "bAddCol", tr("New collection")),
        (tr("RECENT SEARCHES"), "histList", "bClearHist", tr("Clear search history")),
    ]:
        w = QWidget()
        w.setObjectName("sidebarSection")
        section_layout = QVBoxLayout(w)
        section_layout.setContentsMargins(0, 0, 0, 0)
        section_layout.setSpacing(0)
        hW = QWidget()
        hL = QHBoxLayout(hW)
        hL.setContentsMargins(3, 5, 4, 3)
        hL.setSpacing(0)
        lbl = QLabel(tr("HISTORY") if list_attr == "histList" else section_name)
        lbl.setObjectName("sidebarH")
        btn = button("trash" if list_attr == "histList" else "plus", hint, 28)
        setattr(window, plus_fn, btn)
        fold = button("collapse", tr("Collapse ") + section_name.lower(), 26)
        fold.highlight_checked = False
        fold.setCheckable(True)
        fold.toggled.connect(lambda _, i=len(window.sectionButtons): fold_section(window, i))
        window.sectionButtons.append(fold)
        hL.addWidget(fold)
        if list_attr == "histList":
            window.bFoldHistory = fold
        hL.addWidget(lbl, 1)
        if list_attr == "libList":
            window.bMgr = button("library", tr("Manage libraries"), 28)
            hL.addWidget(window.bMgr)
        hL.addWidget(btn)
        section_layout.addWidget(hW)
        if list_attr == "folderTree":
            lst = FolderTree()
            window.folderTree = lst
        else:
            lst = CollectionList() if list_attr == "colList" else QListWidget()
            lst.setObjectName("libList" if list_attr != "histList" else "histList")
            setattr(window, list_attr, lst)
            lst.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            lst.setTextElideMode(Qt.ElideMiddle)
        lst.setMinimumHeight(1)
        lst.setIconSize(QSize(16, 16))
        lst.setAccessibleName(section_name.title())
        section_layout.addWidget(lst, 1)
        window.sbSplit.addWidget(w)
    window.sbSplit.setSizes([130, 210, 150, 130])
    sbl.addWidget(window.sbSplit)
    window.hSplit.addWidget(sb)
    # ── Center + Right ──
    window.centerRightSplit = QSplitter(Qt.Horizontal)
    center = QWidget()
    center.setMinimumWidth(420)
    middle = QVBoxLayout(center)
    middle.setContentsMargins(0, 0, 0, 0)
    results = QWidget()
    results.setObjectName("resultsPanel")
    rl = QVBoxLayout(results)
    rl.setContentsMargins(8, theme.GAP, 8, theme.GAP)
    rl.setSpacing(theme.GAP)
    tabs = QHBoxLayout()
    tabs.setSpacing(4)
    window.tabBar = describe(ClosableTabBar(), tr("Search tabs"))
    window.tabBar.setObjectName("workTabs")
    window.tabBar.setIconSize(QSize(16, 16))
    window.bNewTab = button("plus", tr("New tab"))
    tabs.addWidget(window.tabBar)
    tabs.addWidget(window.bNewTab)
    tabs.addStretch()
    window.bLoops = QPushButton("Loop 二次分析" if is_chinese() else "Analyze loops")
    window.bLoops.clicked.connect(lambda: open_loops(window))
    tabs.addWidget(window.bLoops)
    window.bLocalSearch = QPushButton("中英术语" if is_chinese() else "Bilingual terms")
    window.bLocalSearch.setToolTip("用中英文术语检索文件名、描述和标签" if is_chinese() else "Match bilingual terms in names, descriptions and tags")
    window.bLocalSearch.clicked.connect(lambda: show_local(window))
    tabs.addWidget(window.bLocalSearch)
    window.bClearFilters = button("clear_filters", tr("Clear filters"), 28)
    window.bClearFilters.hide()
    tabs.addWidget(window.bClearFilters)
    rl.addLayout(tabs)
    tools = window.searchTools = QHBoxLayout()
    tools.setSpacing(4)
    window.inp = describe(SearchInput(), tr("Search files"))
    window.inp.setObjectName("search")
    window.inp.setPlaceholderText(tr("Search files"))
    window.inp.setClearButtonEnabled(True)
    add_search_help(window.inp)
    window.inp.setMinimumWidth(98)
    window.cnt = _ResultCount("0 files")
    window.cnt.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    # A transient "Searching…" label must not raise the whole window's minimum width.
    window.cnt.setMinimumWidth(60)
    window.cnt.setObjectName("digits")
    theme.audio_readout(window.cnt)
    window.cnt.setMargin(4)
    window.bRandom = button("dice", tr("Play a random result"))
    window.bRandomMenu = button("collapse", tr("Random file, take or parameters"), 20)
    window.bRandomMenu.setFocusPolicy(Qt.ClickFocus)
    window.bRandom.clicked.connect(lambda: random_sound(window))
    window.bFilters = button("filters", tr("Advanced search · Keywords, UCS, format and audio properties"))
    window.bOnlyMarked = button("check_box", tr("Only show marked files"))
    window.bOnlyMarked.setCheckable(True)
    window.bAnalyzer = button("analyzer", tr("Analyzer · Spectrogram, BPM and key"))
    window.bScope = search_scope_button(window)
    tools.addWidget(window.bScope)
    tools.addWidget(window.inp, 1)
    window.personalFilters = PersonalFilters(window)
    tools.addWidget(window.bRandom)
    tools.addWidget(window.bRandomMenu)
    tools.addWidget(window.bFilters)
    tools.addWidget(window.personalFilters.button)
    tools.addWidget(window.bOnlyMarked)
    tools.addWidget(window.bAnalyzer)
    tools.addWidget(window.cnt)
    rl.addLayout(tools)
    rl.addWidget(window.personalFilters)
    window.similarity = SearchNotice()
    window.searchNotice = SearchNotice()
    rl.addWidget(window.similarity)
    window.task = TaskRow()
    window.feedback = Feedback(root, sb)
    rl.addWidget(window.task)
    window.clipMatches = QListWidget()
    window.clipMatches.setObjectName("clipMatches")
    window.clipMatches.setAccessibleName(tr("Matching clips"))
    window.clipMatches.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    window.clipMatches.setTextElideMode(Qt.ElideMiddle)
    window.clipMatches.setUniformItemSizes(True)
    window.clipMatches.hide()
    window.clipMatches.itemActivated.connect(lambda item: window._audition.play_take(item.data(Qt.UserRole)))
    rl.addWidget(window.clipMatches)
    # Table + waveform
    window.vSplit = QSplitter(Qt.Vertical)
    window.tbl = FileTable()
    empty = QVBoxLayout(window.tbl.viewport())
    empty.setContentsMargins(8, 0, 8, 0)
    empty.addWidget(window.searchNotice, 0, Qt.AlignCenter)
    window.searchNotice.label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    window.searchNotice.action.setObjectName("primary")
    window.searchNotice.layout().setSpacing(12)
    window.tbl.setColumnCount(len(window.COLS))
    window.tbl.setHorizontalHeaderLabels(window.COLS)
    hdr = window.tbl.horizontalHeader()
    hdr.setSectionResizeMode(QHeaderView.Interactive)
    hdr.setStretchLastSection(False)
    hdr.setSectionsMovable(True)

    for ci, cw in DEFAULT_COL_WIDTHS.items():
        hdr.resizeSection(ci, cw)
    # Apply default visual column order
    for vi, li in enumerate(DEFAULT_COL_ORDER):
        cur_vi = hdr.visualIndex(li)
        if cur_vi != vi:
            hdr.moveSection(cur_vi, vi)

    window.tbl.verticalHeader().setVisible(False)
    window.tbl.setAlternatingRowColors(True)
    hdr.setSectionsClickable(True)
    hdr.setSortIndicatorShown(True)
    hdr.setSortIndicator(COL_FILENAME, Qt.AscendingOrder)
    hdr.sortIndicatorChanged.connect(window._sort_changed)
    for col in window._hidden_cols:
        window.tbl.setColumnHidden(col, True)
    window.tbl.setup_columns()
    window.tbl.setShowGrid(False)
    window.tbl.setAccessibleName(tr("Search results"))
    window.tbl.setAccessibleDescription(
        tr("Up and Down select a sound. Space plays or stops. Tab moves to preview controls.")
    )
    window.tbl.model().marked_paths = window._marked_paths
    window._mark_delegate = MarkDelegate(window._marked_paths, window.tbl)
    window.tbl.setItemDelegateForColumn(COL_MARK, window._mark_delegate)
    window._wf_delegate = WaveformDelegate(window.tbl)
    window.tbl.setItemDelegateForColumn(COL_WAVEFORM, window._wf_delegate)
    window._bright_delegate = PercentBarDelegate(window.tbl)
    window.tbl.setItemDelegateForColumn(COL_BRIGHTNESS, window._bright_delegate)
    window._harm_delegate = PercentBarDelegate(window.tbl)
    window.tbl.setItemDelegateForColumn(COL_HARMONICITY, window._harm_delegate)
    window._noise_delegate = PercentBarDelegate(window.tbl)
    window.tbl.setItemDelegateForColumn(COL_NOISINESS, window._noise_delegate)
    window.tbl.setObjectName("resultsTable")
    rl.addWidget(window.tbl, 1)
    window.space = SpaceView(window, results)
    rl.addWidget(window.space, 1)
    window.vSplit.addWidget(results)
    bot = QWidget()
    bot.setObjectName("playerPanel")
    bv = QVBoxLayout(bot)
    bv.setContentsMargins(8, theme.GAP, 8, 3)
    bv.setSpacing(5)
    summary = QHBoxLayout()
    window.waveTools = summary
    summary.setSpacing(4)
    window.spdSld = describe(SpeedDial(), tr("Speed · Drag up or down · Wheel by semitone · Double-click to reset"))
    window.bSpeed = button("speed", tr("Reset speed to 100%"), 22)
    window.bSpeed.setParent(window.spdSld)
    window.bSpeed.setAttribute(Qt.WA_TransparentForMouseEvents)
    window.bSpeed.move(7, 7)
    window.bSpeed.setIconSize(QSize(17, 17))
    window.bSpeed.clicked.connect(lambda: set_speed(window, 1))
    window.spdSld.resetRequested.connect(window.bSpeed.click)
    window.spdLabel = SpeedReadout(window)
    window.spdLabel.setObjectName("digits")
    summary.addWidget(window.spdSld)
    summary.addWidget(window.spdLabel)
    build_speed(window, summary)
    window.bTake = describe(
        QPushButton(icon("take", signal_checked=True), tr("Take")), tr("Take mode · Select a detected sound · Left / Right to audition")
    )
    window.bTake.setObjectName("takeMode")
    window.bTake.setCheckable(True)
    window.bTake.setIconSize(QSize(16, 16))
    window.bTake.setFixedHeight(28)
    window.bTakeMenu = button("collapse", tr("Take playback, sync and detection settings"), 22)
    summary.addWidget(window.bTake)
    summary.addWidget(window.bTakeMenu)
    summary.addSpacing(16)
    window.bLoopMaker = describe(
        QPushButton(icon("loop"), tr("Loop Maker")), tr("Edit a loop from the selection or the entire recording")
    )
    window.bLoopMaker.setIconSize(QSize(16, 16))
    window.bLoopMaker.setFixedHeight(28)
    window.bLoopMaker.setEnabled(False)
    summary.addWidget(window.bLoopMaker)
    window.bVariations = QPushButton(tr("Make variations"))
    window.bVariations.setObjectName("addClip")
    window.bVariations.setFixedHeight(28)
    window.bVariations.hide()
    summary.addWidget(window.bVariations)

    def make_variations():
        from .creation import open_variation

        open_variation(window)

    def update_variations():
        from .creation import can_import

        visible = can_import(window, window.tbl.selection_count())
        if window.bVariations.isHidden() == visible:
            window.bVariations.setVisible(visible)
            window.refresh_transport()

    window.bVariations.clicked.connect(make_variations)
    window.tbl.selectionModel().selectionChanged.connect(update_variations)
    window.tbl.model().modelReset.connect(update_variations)
    summary.addStretch()
    window.bUndoClip = describe(QPushButton(tr("Undo")), tr("Undo adding clips"))
    window.bUndoClip.hide()
    window.bUndoClip.clicked.connect(lambda: window.clips.undo())
    summary.addWidget(window.bUndoClip)
    window.bUpdateClip = describe(QPushButton(tr("Update Clip")), tr("Update Clip"))
    window.bUpdateClip.setObjectName("addClip")
    window.bUpdateClip.hide()
    window.bUpdateClip.clicked.connect(lambda: window._audition.update_clip())
    summary.addWidget(window.bUpdateClip)
    # Keep the preview's programmatic readouts out of the visible toolbar.
    window.lInfo = FileSummary()
    window.lPos = QLabel("00:00.000")
    window.lPos.setProperty("playheadTime", True)
    window.lDur = QLabel("00:00.000")
    window.lPos.setAccessibleDescription(tr("Position"))
    window.lDur.setAccessibleDescription(tr("Duration"))
    for label in (window.lInfo, window.lPos, window.lDur):
        label.setParent(bot)
        label.hide()
        label.setObjectName("secondary")
        theme.audio_readout(label)
    window.bZoomRange = button("zoom_range", tr("Zoom to selection"), 28)
    window.bFitAll = button("fit_range", tr("Show entire file"), 28)
    window.bClearRange = button("x_mark", tr("Clear selection"), 28)
    for tool in (window.bZoomRange, window.bFitAll, window.bClearRange):
        summary.addWidget(tool)
    bv.addLayout(summary)
    wr = QHBoxLayout()
    wr.setSpacing(4)
    window.wav = Waveform()
    window.bZoomRange.clicked.connect(window.wav.fit_selection)
    window.bFitAll.clicked.connect(window.wav.fit_all)
    window.bClearRange.clicked.connect(window.wav.clear_selection)
    window.wav.viewChanged.connect(window._sync_wave_tools)
    window._sync_wave_tools()
    window.zoomSld = ZoomSlider()
    wr.addWidget(window.wav, 1)
    wr.addWidget(window.zoomSld)
    bv.addLayout(wr)
    # Progress bar row (toggleable)
    window.progressRow = QWidget()
    tl = QHBoxLayout(window.progressRow)
    tl.setContentsMargins(0, 0, 0, 0)
    tl.setSpacing(6)
    window.sld = PositionSlider(Qt.Horizontal)
    window.sld.setRange(0, 10000)
    tl.addWidget(window.sld, 1)
    bv.addWidget(window.progressRow)
    window.progressRow.setVisible(window._settings.get("show_progress_bar", False))
    # Transport
    window.transport = QWidget()
    window.transport.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    transport_row = QHBoxLayout(window.transport)
    transport_row.setContentsMargins(0, 0, 0, 0)
    transport_row.setSpacing(4)
    window.bPlay = TransportButton("play", tr("Play"), tr("Play (Space)"))
    window.bPlay.setObjectName("playPause")
    window.bStop = TransportButton("stop", tr("Stop"), tr("Stop playback (Space)"))
    window.bLoop = TransportButton("loop", tr("Loop"), tr("Loop playback · Right-click for Loop Maker"))
    window.bLoop.setCheckable(True)
    for b in (window.bPlay, window.bStop, window.bLoop):
        transport_row.addWidget(b)
    build_audition(window, transport_row)
    window.volSld = describe(VolumeSlider(), tr("Volume · double-click to reset"))
    describe(window.sld, tr("Playback position"))
    describe(window.zoomSld, tr("Vertical zoom · Ctrl+wheel · double-click to reset"))
    describe(
        window.wav,
        tr("Drag above the bottom fifth to select · Shift+drag anywhere to select\n"
        "Drag from the bottom fifth to send the selection or region to your DAW\n"
        "Click or Esc to clear the selection · Wheel to zoom · Middle-drag or Shift+wheel to pan"),
    )
    transport_row.addStretch()
    window.bVolume = button("volume", tr("Reset volume to 100%"), 28)
    window.bVolume.clicked.connect(lambda: window.volSld.setValue(100))
    window.bVolume.setIconSize(QSize(20, 20))
    transport_row.addWidget(window.bVolume)
    transport_row.addWidget(window.volSld)
    window.volLabel = VolumeReadout(bot, window.volSld)
    window.transport.installEventFilter(window)
    bot.installEventFilter(window)
    for control in (
        window.tabBar,
        window.folderTree,
        window.histList,
        window.zoomSld,
        window.sld,
        window.volSld,
        window.spdSld,
    ):
        control.installEventFilter(window)
    bv.addWidget(window.transport)
    window.vSplit.addWidget(bot)
    window.vSplit.setSizes([480, 294])
    middle.addWidget(window.vSplit)
    window.centerRightSplit.addWidget(center)
    window.infoPanel = FileInfoPanel()
    window.infoPanel.stack.setSpacing(theme.GAP)
    window.personalInfo = PersonalInfo(window)
    window.infoPanel.set_personal(window.personalInfo)
    window.ucsBrowser = UCSBrowser(window)
    window.clips = ClipPanel(window)
    window.ucsBrowser.pages.addWidget(window.clips)
    window.eq = Equalizer(window.player)
    window.wav.muteChanged.connect(window.eq.set_mute)
    window.eq.changed.connect(lambda processing: setattr(window.wav, "processing", processing))
    window.infoPanel._covers = window._settings.setdefault("library_covers", {})
    window._cover_delegate = CoverDelegate(window.tbl, window.infoPanel)
    window.tbl.setItemDelegateForColumn(COL_COVER, window._cover_delegate)
    window.infoPanel.set_equalizer(window.eq)
    theme.round_panel(window.infoPanel.scroll)
    window.centerRightSplit.addWidget(window.infoPanel)
    for panel in (window.tbl, window.wav, *(window.sbSplit.widget(i) for i in range(window.sbSplit.count()))):
        theme.round_panel(panel)
    window.centerRightSplit.setSizes([1000, 280])
    if not window._settings.get("show_info_panel", True):
        window.infoPanel.hide()
    window.hSplit.addWidget(window.centerRightSplit)
    window.hSplit.setSizes([220, 1280])
    window.hSplit.setContentsMargins(theme.GAP, theme.GAP, theme.GAP, theme.GAP)
    ml.addWidget(window.hSplit)
    window.createWorkspace = None

    def toggle_create(visible):
        from .creation import toggle_workspace

        toggle_workspace(window, visible)
        if not visible:
            update_variations()

    window.bCreate.toggled.connect(toggle_create)
    for splitter in (window.hSplit, window.centerRightSplit, window.vSplit):
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(theme.GAP)
    window.hSplit.setStretchFactor(1, 1)
    window.centerRightSplit.setStretchFactor(0, 1)
    window.vSplit.setStretchFactor(0, 1)
    window.vSplit.splitterMoved.connect(lambda: setattr(window, "_manual_wave_height", True))
    window.tbl._layout_timer.timeout.connect(lambda: fit_results_height(window))
    for trigger, panel in ((window.bSidebar, sb), (window.bToggleInfo, window.infoPanel)):
        trigger.toggled.connect(lambda opened, t=trigger, p=panel: panel_transition(t, p, opened))
    window.infoPanel.setAccessibleName(tr("File inspector"))
    window.wav.setAccessibleName(tr("Waveform"))
    window.cnt.setAccessibleDescription(tr("Search result count"))
    window.inp.setAccessibleDescription(
        tr("Down selects suggestions. Tab accepts a suggestion. Escape returns to results.")
    )
    window.tbl.setTabKeyNavigation(False)
    # Keep the data grid one tab stop and follow the visible toolbar order.
    order = (
        window.bList,
        window.bSpace,
        window.bCreate,
        window.bClearFilters,
        window.bScope,
        window.inp,
        window.bRandom,
        window.bFilters,
        window.personalFilters.button,
        window.bOnlyMarked,
        window.bAnalyzer,
        window.similarity.action,
        window.searchNotice.action,
        window.task.cancel,
        window.clipMatches,
        window.tbl,
        window.space,
        window.bZoomRange,
        window.bFitAll,
        window.bClearRange,
        *window.wav.channel_buttons,
        window.zoomSld,
        window.sld,
        window.bPlay,
        window.bStop,
        window.bLoop,
        window.bReverse,
        window.bMatch,
        *window.reference_buttons.values(),
        window.bVolume,
        window.volSld,
        window.spdSld,
        window.bSpeed,
        window.spdLabel,
        window.pitchLabel,
        window.bSteps,
        window.bResetTransport,
        window.bTake,
        window.bTakeMenu,
        window.bLoopMaker,
        window.bUndoClip,
        window.bUpdateClip,
        window.infoPanel,
    )
    for first, second in zip(order, order[1:]):
        QWidget.setTabOrder(first, second)
    bind_shortcuts(window)
