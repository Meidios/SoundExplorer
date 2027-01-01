"""Workspace geometry. Qt restores screen placement and constrains off-screen windows."""

from PySide6.QtCore import QByteArray, QEasingCurve, QSignalBlocker, Qt, QVariantAnimation

from . import motion
from .i18n import tr


def adapt_workspace(window):
    narrow = window.width() < 1100
    if not narrow:
        window._inspector_override = False
    show = window._settings.get("show_info_panel", True) and (not narrow or window._inspector_override)
    if window.bToggleInfo.isChecked() != show:
        with QSignalBlocker(window.bToggleInfo):
            window.bToggleInfo.setChecked(show)
        window.infoPanel.setVisible(show)
    fit_results_height(window)
    fit_sidebar(window)
    window.refresh_transport()


def fit_results_height(window):
    if window._manual_wave_height or not window.isVisible() or window.bSpace.isChecked():
        return
    table = window.tbl
    splitter = window.vSplit
    available = splitter.height() - splitter.handleWidth()
    results_panel = splitter.widget(0)
    chrome = results_panel.height() - table.viewport().height()
    row = table.verticalHeader().defaultSectionSize()
    # Align the last visible result above the scroll bar. Respect the minimum
    # waveform height when filters and progress rows consume extra room.
    target = min(294, max(184, window.height() - 370))
    minimum = splitter.widget(1).minimumSizeHint().height()
    space = available - chrome
    rows = min(round((space - target) / row), (space - minimum) // row)
    results = chrome + max(2, rows) * row
    if results_panel.height() != results:
        splitter.setSizes([results, max(minimum, available - results)])


def fit_sidebar(window):
    if window._sidebar_animation is not None:
        return
    splitter = window.sbSplit
    if window._sidebar_sizes:
        sizes = window._sidebar_sizes.copy()
    else:
        row = max(30, window.fontMetrics().height() + 13)
        sizes = [
            40 + row * min(4, window.libList.count()),
            0,
            40 + row * min(4, window.colList.count()),
            40 + row * min(4, window.histList.count()),
        ]
        # Give remaining space to folders, or to an open list when folded.
        flexible = next((i for i in (1, 2, 3, 0) if not window.sectionButtons[i].isChecked()), 0)
        for i, button in enumerate(window.sectionButtons):
            if button.isChecked():
                sizes[i] = 36
        sizes[flexible] += max(110, splitter.height() - sum(sizes) - 3 * splitter.handleWidth())
    splitter.setSizes(sizes)


def remember_sidebar(window):
    sizes = window.sbSplit.sizes()
    for i, button in enumerate(window.sectionButtons):
        if button.isChecked():
            sizes[i] = window._sidebar_sizes[i] if window._sidebar_sizes else 120
    window._sidebar_sizes = sizes
    if window._sidebar_animation is not None:
        _finish_sidebar(window)


def _finish_sidebar(window):
    animation = window._sidebar_animation
    if animation is not None:
        window._sidebar_animation = None
        animation.stop()
        animation.deleteLater()
    splitter = window.sbSplit
    splitter.setMinimumHeight(0)
    splitter.setMaximumHeight(16777215)
    for i, button in enumerate(window.sectionButtons):
        section = splitter.widget(i)
        view = section.layout().itemAt(1).widget()
        collapsed = button.isChecked()
        view.setHidden(collapsed)
        section.setMaximumHeight(section.sizeHint().height() if collapsed else 16777215)
    folded = all(button.isChecked() for button in window.sectionButtons)
    window.sidebar.layout().setAlignment(splitter, Qt.AlignTop if folded else Qt.Alignment())
    window.sidebar.layout().activate()
    fit_sidebar(window)


def _describe_section(window, index, animate=False):
    button = window.sectionButtons[index]
    view = window.sbSplit.widget(index).layout().itemAt(1).widget()
    collapsed = button.isChecked()
    motion.disclosure(button, view, not collapsed, animate=animate)
    label = (tr("Expand ") if collapsed else tr("Collapse ")) + view.accessibleName().lower()
    button.setToolTip(label)
    button.setAccessibleName(label)


def restore_sections(window, states=()):
    for i, button in enumerate(window.sectionButtons):
        with QSignalBlocker(button):
            button.setChecked(bool(states[i]) if i < len(states) else False)
        _describe_section(window, i)
    _finish_sidebar(window)


def fold_section(window, index):
    splitter = window.sbSplit
    start = splitter.sizes()
    _describe_section(window, index, animate=True)
    # Let the splitter solve the final sizes with its real constraints, including
    # any saved manual proportions. Reverse from the current frame on rapid clicks.
    _finish_sidebar(window)
    end = splitter.sizes()
    if not splitter.isVisible() or motion.reduced(window) or start == end:
        return
    for i, (before, after) in enumerate(zip(start, end)):
        if before != after:
            section = splitter.widget(i)
            section.setMaximumHeight(16777215)
            section.layout().itemAt(1).widget().show()
    changing_height = sum(start) != sum(end)
    window.sidebar.layout().setAlignment(splitter, Qt.AlignTop if changing_height else Qt.Alignment())

    def move(progress):
        sizes = [round(a + (b - a) * progress) for a, b in zip(start, end)]
        # When the last open section closes there is no neighbor to absorb
        # free space. Constrain the splitter itself during this transition.
        if changing_height:
            splitter.setFixedHeight(sum(sizes) + (len(sizes) - 1) * splitter.handleWidth())
            window.sidebar.layout().activate()
        splitter.setSizes(sizes)

    animation = window._sidebar_animation = QVariantAnimation(splitter)
    animation.setDuration(motion.PANEL_MS)
    animation.setEasingCurve(QEasingCurve.OutCubic)
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.valueChanged.connect(move)
    animation.finished.connect(lambda: _finish_sidebar(window))
    move(0)
    animation.start()


def capture_layout(window):
    table = window.tbl
    header = table.horizontalHeader()
    order = [header.logicalIndex(i) for i in range(header.count())]
    return {
        "auto_library": table.auto_library,
        "space_view": window.bSpace.isChecked(),
        "space_ucs": window.space.using_ucs,
        "space_segments": window.space.segment_mode,
        "auto_description_width": table.auto_description_width,
        "compact_rows": table.compact,
        "pin_filename": table.pin_name,
        "columns": [{"logical": i, "width": header.sectionSize(i)} for i in order],
        "hidden_columns": [i for i in order if table.isColumnHidden(i)],
        "sort_column": header.sortIndicatorSection(),
        "sort_descending": header.sortIndicatorOrder() == Qt.DescendingOrder,
        "header": bytes(header.saveState().toBase64()).decode("ascii"),
        "geometry": bytes(window.saveGeometry().toBase64()).decode("ascii"),
        "window_w": window.width(),
        "window_h": window.height(),
        "show_sidebar": window.bSidebar.isChecked(),
        # sizes() reports zero while hidden. Preserve Qt's last visible widths too.
        "outer_splitter": bytes(window.hSplit.saveState().toBase64()).decode("ascii"),
        "inner_splitter": bytes(window.centerRightSplit.saveState().toBase64()).decode("ascii"),
        "show_info_panel": window._settings.get("show_info_panel", True),
        "inspector_override": window._inspector_override,
        "manual_wave_height": window._manual_wave_height,
        "manual_sidebar": bool(window._sidebar_sizes),
        "collapsed_sections": [button.isChecked() for button in window.sectionButtons],
        "hSplit": window.hSplit.sizes(),
        "vSplit": window.vSplit.sizes(),
        "centerRight": window.centerRightSplit.sizes(),
        "history_collapsed": window.bFoldHistory.isChecked(),
        "sbSplit": window._sidebar_sizes or window.sbSplit.sizes(),
    }


def restore_layout(window, data):
    if not isinstance(data, dict):
        raise ValueError(tr("Invalid workspace"))
    if "geometry" not in data or not window.restoreGeometry(QByteArray.fromBase64(data["geometry"].encode("ascii"))):
        if "window_w" in data:
            area = window.screen().availableGeometry()
            window.resize(min(area.width(), data["window_w"]), min(area.height(), data.get("window_h", 850)))
    left = data.get("hSplit") or [1, 1]
    right = data.get("centerRight") or [1, 1]
    if not all(isinstance(pair, list) and len(pair) == 2 for pair in (left, right)):
        raise ValueError(tr("Invalid splitter sizes"))
    sidebar = bool(data.get("show_sidebar", left[0] != 0))
    with QSignalBlocker(window.bSidebar):
        window.bSidebar.setChecked(sidebar)
    show = bool(data.get("show_info_panel", right[-1] != 0))
    window._settings["show_info_panel"] = show
    window._inspector_override = bool(data.get("inspector_override", False))
    window._manual_wave_height = bool(data.get("manual_wave_height", "vSplit" in data))
    window._sidebar_sizes = None
    restore_sections(window)
    for key, splitter in (
        ("hSplit", window.hSplit),
        ("vSplit", window.vSplit),
        ("centerRight", window.centerRightSplit),
        ("sbSplit", window.sbSplit),
    ):
        state_key = {"hSplit": "outer_splitter", "centerRight": "inner_splitter"}.get(key)
        if (
            state_key
            and state_key in data
            and splitter.restoreState(QByteArray.fromBase64(data[state_key].encode("ascii")))
        ):
            splitter.setHandleWidth(window.vSplit.handleWidth())
            continue
        sizes = data.get(key)
        if isinstance(sizes, list) and len(sizes) == splitter.count():
            if key == "hSplit" and sizes[0] == 0:
                sizes = [220, sizes[1]]
            if key == "centerRight" and sizes[1] == 0:
                sizes = [sizes[0], 280]
            splitter.setSizes(sizes)
    if data.get("manual_sidebar", True) and isinstance(data.get("sbSplit"), list) and len(data["sbSplit"]) == 4:
        window._sidebar_sizes = data["sbSplit"].copy()
    collapsed = data.get("collapsed_sections", [False, False, False, data.get("history_collapsed")])
    restore_sections(window, collapsed)
    # Native splitter state can contain visibility from a previous window size.
    window.sidebar.setVisible(sidebar)
    window.space.restore(data.get("space_view") is True, data.get("space_ucs") is True, data.get("space_segments") is True)
    adapt_workspace(window)
    window.infoPanel.setVisible(window.bToggleInfo.isChecked())
    table = window.tbl
    header = table.horizontalHeader()
    hidden = set(data.get("hidden_columns", window._hidden_cols))
    from .results import COL_COVER, COL_FILENAME, DEFAULT_COL_WIDTHS, PERSONAL_COLUMNS
    saved = data.get("columns", [])
    if saved and not any(col.get("logical") in PERSONAL_COLUMNS for col in saved):
        hidden.update(PERSONAL_COLUMNS)
        for column in PERSONAL_COLUMNS:
            header.resizeSection(column, DEFAULT_COL_WIDTHS[column])
    # The native state also retains the last width of hidden columns.
    if "header" not in data or not header.restoreState(QByteArray.fromBase64(data["header"].encode("ascii"))):
        for vi, col in enumerate(data.get("columns", [])):
            logical = col["logical"]
            if vi >= header.count() or not 0 <= logical < header.count():
                continue
            header.moveSection(header.visualIndex(logical), vi)
            if col["width"] > 0:
                header.resizeSection(logical, col["width"])
    if not any(col.get("logical") == COL_COVER for col in saved):
        # Old headers append new sections at the far right, beyond the visible file fields.
        hidden.add(COL_COVER)
        cover = header.visualIndex(COL_COVER)
        name = header.visualIndex(COL_FILENAME)
        header.moveSection(cover, name - 1 if cover < name else name)
        header.resizeSection(COL_COVER, DEFAULT_COL_WIDTHS[COL_COVER])
    for i in range(header.count()):
        table.setColumnHidden(i, i in hidden)
    table.auto_library = bool(data.get("auto_library", "hidden_columns" not in data and "header" not in data))
    table.auto_description_width = data.get("auto_description_width")
    table.compact = bool(data.get("compact_rows", False))
    table.pin_name = bool(data.get("pin_filename", True))
    table.update_density()
    table._schedule_fit()
    from .results import SORT_FIELDS
    column = data.get("sort_column", header.sortIndicatorSection())
    if column in SORT_FIELDS:
        descending = data.get("sort_descending", header.sortIndicatorOrder() == Qt.DescendingOrder)
        order = Qt.DescendingOrder if descending else Qt.AscendingOrder
        with QSignalBlocker(header):
            header.setSortIndicator(column, order)
        if window._sort_order != (column, order):
            window._sort_order = (column, order)
            window._refresh()
    return hidden
