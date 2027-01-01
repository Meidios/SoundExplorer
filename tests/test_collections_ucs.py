import subprocess
import sys
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QMimeData, QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.processing import Band, Processing
from soundexplorer_ui.results import COL_FILENAME, TableSelection


def test_collection_submenu_uses_opening_selection_and_supports_creation(window, app_module, tmp_path, monkeypatch):  # noqa: F811
    wait_results(window, 0)
    paths = tuple(str(tmp_path / name) for name in ("one.wav", "two.wav"))
    table = window.tbl
    table.set_rows([sample(Path(path)) for path in paths], TableSelection(paths, paths[0]))
    pos = table.visualRect(table.model().index(0, COL_FILENAME)).center()
    db = window.coldb
    choices = []

    class Menu(QMenu):
        def exec(self, pos):
            target = next(a for a in self.actions() if a.text() == "Add to Collection")
            commands = {a.text(): a for a in target.menu().actions() if not a.isSeparator()}
            assert all(not a.icon().isNull() for a in commands.values())
            choices.append(list(commands))
            table.restore_selection(TableSelection((paths[1],), paths[1]))
            commands[choice].trigger()

    monkeypatch.setattr(app_module, "QMenu", Menu)
    prompt = MagicMock(side_effect=[("", False), ("  Ice & snow  ", True), ("Foam", True)])
    monkeypatch.setattr(QInputDialog, "getText", prompt)
    choice = "New collection…"
    window._tbl_ctx(pos)
    assert choices == [[choice]] and not db.list_collections()
    table.restore_selection(TableSelection(paths, paths[0]))
    window._tbl_ctx(pos)
    first = db.list_collections()[0][0]
    assert db.get_collection_paths(first) == list(paths)
    window._tbl_ctx(pos)
    second = next(cid for cid, name in db.list_collections() if name == "Foam")
    assert db.get_collection_paths(second) == [paths[1]]
    choice = "Foam"
    table.restore_selection(TableSelection(paths, paths[0]))
    window._tbl_ctx(pos)
    assert choices[-1] == ["Foam", "Ice && snow", "New collection…"]
    assert db.get_collection_paths(second) == list(paths) and prompt.call_count == 3
    assert window.colList.item(0).text().strip() == "Foam  (2)"


def _show_drop_target(w):
    # At high DPI the collection can lie below the virtual Qt screen, outside widgetAt().
    viewport = w.colList.viewport()
    target = viewport.mapToGlobal(w.colList.visualItemRect(w.colList.item(0)).center())
    screen = w.screen().geometry()
    if not screen.contains(target):
        w.move(w.pos() + screen.center() - target)
        QApplication.processEvents()


def test_drop_results_on_collection(request, tmp_path):
    # Run a real drag with a virtual pointer, including the frozen filename column.
    if not QApplication.instance() or QApplication.platformName() != "minimal":
        subprocess.run(
            [sys.executable, "-B", "-c", "from PySide6.QtWidgets import QApplication; import pytest,sys; "
             "app=QApplication(['test','-platform','minimal']); sys.exit(pytest.main(sys.argv[1:]))",
             "-p", "no:cacheprovider", "-q", "--tb=short", f"{__file__}::{request.node.name}"],
            check=True, timeout=40,
        )
        return
    w = request.getfixturevalue("window")
    wait_results(w, 0)
    w._settings["auto_play"] = False
    w.resize(1200, 760)
    w.move(0, 0)
    paths = tuple(str(tmp_path / f"音效 {i}.wav") for i in range(10))
    for path in paths:
        sf.write(path, np.zeros(4096), 48000)
    table = w.tbl
    table.set_rows([sample(Path(p)) for p in paths])
    targets = w.colList
    first, _ = w.coldb.create_collection("A")
    second, _ = w.coldb.create_collection("B")
    w._update_col_list()
    delivered = []
    table.delivered.connect(lambda *args: delivered.append(args))
    hover = []

    def drop():
        point = targets.visualItemRect(targets.item(row)).center()
        QTest.mouseMove(table.viewport(), QPoint(42, 30), 5)
        QTest.mouseMove(targets.viewport(), point, 5)
        hover.append(targets.drop_row)
        QTest.mouseRelease(targets.viewport(), Qt.LeftButton, Qt.NoModifier, point, 5)

    table.transferStatus.connect(lambda text: QTimer.singleShot(5, drop) if "ready" in text else None)
    for row, view, selection in ((0, table, paths[:1]), (1, table.frozen, paths)):
        table.restore_selection(TableSelection(selection, paths[0]))
        if view is table.frozen:
            table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
            table.sync_frozen()
            w.wav.processing = Processing((Band(800, 3),))
        QApplication.processEvents()
        assert view.isVisible() and targets.isVisible()
        _show_drop_target(w)
        point = view.visualRect(table.model().index(0, COL_FILENAME)).center()
        QTest.mousePress(view.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        QTest.mouseMove(view.viewport(), point + QPoint(QApplication.startDragDistance() + 10, 0))
        until(lambda: w.coldb.get_collection_count((first, second)[row]) == len(selection))
        assert hover[-1] == row and targets.drop_row == -1
        assert w.coldb.get_collection_paths((first, second)[row]) == list(selection)
        assert w._collection_filter is None and not delivered and not view.drag_paths
    assert not list(Path(w.wav._transfer_dir).glob("*.wav"))


@pytest.mark.parametrize("action", ["drop", "escape", "selection"])
def test_fast_collection_drop_does_not_wait_for_external_transfer(window, tmp_path, monkeypatch, action):  # noqa: F811
    from soundexplorer_services.file_tasks import FileDragCheck

    started, finish = Event(), Event()

    def slow_check(check):
        started.set()
        finish.wait(5)

    monkeypatch.setattr(FileDragCheck, "run", slow_check)
    w = window
    w.move(0, 0)
    w.resize(1200, 740)
    wait_results(w, 0)
    cid, _ = w.coldb.create_collection("Quick")
    w._update_col_list()
    paths = tuple(str(tmp_path / f"slow-{i}.wav") for i in range(3))
    table = w.tbl
    table.set_rows([sample(Path(path)) for path in paths], TableSelection(paths, paths[0]))
    QApplication.processEvents()
    _show_drop_target(w)
    view = table.viewport()
    point = table.visualRect(table.model().index(0, COL_FILENAME)).center()
    dest = w.colList.visualItemRect(w.colList.item(0)).center()
    drop = view.mapFromGlobal(w.colList.viewport().mapToGlobal(dest))
    try:
        QTest.mousePress(view, Qt.LeftButton, Qt.NoModifier, point)
        QTest.mouseMove(view, point + QPoint(QApplication.startDragDistance() + 10, 0))
        until(started.is_set)
        QTest.mouseMove(view, drop)
        assert w.colList.drop_row == 0
        if action == "escape":
            QTest.keyClick(table, Qt.Key_Escape)
        elif action == "selection":
            table.clearSelection()
        if action != "drop":
            assert table.drag_check.cancelled and w.colList.drop_row == -1
        QTest.mouseRelease(view, Qt.LeftButton, Qt.NoModifier, drop)
        QApplication.processEvents()
        assert w.coldb.get_collection_count(cid) == (3 if action == "drop" else 0)
        assert table.drag_check.cancelled and w.colList.drop_row == -1
    finally:
        finish.set()
        until(lambda: table.drag_check is None)


def test_collection_list_rejects_external_urls(window, tmp_path):  # noqa: F811
    cid, _ = window.coldb.create_collection("Only indexed results")
    window._update_col_list()
    targets = window.colList
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(tmp_path / "other.wav"))])
    point = targets.visualItemRect(targets.item(0)).center()
    args = point, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
    enter = QDragEnterEvent(*args)
    targets.dragEnterEvent(enter)
    drop = QDropEvent(*args)
    targets.dropEvent(drop)
    QApplication.processEvents()
    assert not enter.isAccepted() and not drop.isAccepted() and targets.drop_row == -1
    assert window.coldb.get_collection_count(cid) == 0


def test_library_ucs_counts_follow_the_index_and_filter_only_the_current_library(window, tmp_path):  # noqa: F811
    w = window
    w.resize(1300, 800)
    wait_results(w, 0)
    w.db.upsert_many([
        dict(sample(tmp_path / "helmet.wav"), cateid="weaparmr"),
        dict(sample(tmp_path / "plate.wav"), cat="WEAPONS", subcat="armor", cateid="WEAPArmr"),
        dict(sample(tmp_path / "axe.wav"), cat="weapons", subcat="AXE"),
        dict(sample(tmp_path / "generic.wav"), cat="Weapons"),
        dict(sample(tmp_path / "missing.wav"), cat="WEAPONS", subcat="ARMOR"),
        dict(sample(tmp_path / "unrelated.wav"), cat="unknown", subcat="ARMOR"),
    ])
    with w.db.conn:
        w.db.conn.execute("UPDATE files SET is_missing=1 WHERE name='missing.wav'")
    other = w.dbmgr.create("Other")
    other.upsert(dict(sample(tmp_path / "different.wav"), cateid="WEAPArmr"))
    other.conn.close()
    w._populate_lib_list()
    w.inp.setText("nothing matches")
    w._set_scope(())
    w._active_tab.authorized_only = True
    w._set_filters(type(w._filters)(channels=8), True)
    browser = w.ucsBrowser
    w._open_ucs()
    assert browser.all_ucs.isChecked()
    browser.library_ucs.click()
    until(lambda: browser.counts is not None)
    parent = browser.items["WEAPONS"]
    armor = parent.child(0)
    assert parent.text(1) == "4" and armor.text(1) == "2"
    assert [name for name, item in browser.items.items() if not item.isHidden()] == ["WEAPONS"]
    assert sum(not parent.child(i).isHidden() for i in range(parent.childCount())) == 2
    tree = browser.tree
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(parent).center())
    wait_results(w, 4)
    assert not w.inp.text() and w._databases() == (w.db.path,)
    assert not w._active_tab.authorized_only and not w.bOnlyMarked.isChecked() and not w._filters.channels
    browser.search.setText("护甲 WEAPArmr")
    assert not armor.isHidden() and parent.child(1).isHidden()
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualItemRect(armor).center())
    wait_results(w, 2)
    assert {r["name"] for r in w.tbl.model().rows} == {"helmet.wav", "plate.wav"}
    browser.search.clear()
    before = browser._counts_token
    assert w._switch_lib("Other")
    browser.counts_ready(before, {("WEAPONS", ""): 100})
    until(lambda: parent.text(1) == "1" and armor.text(1) == "1")
    assert parent.child(1).isHidden()
    browser.all_ucs.click()
    assert tree.isColumnHidden(1) and not parent.child(1).isHidden()
    assert all(not item.isHidden() for item in browser.items.values())


def test_ucs_wave_icon_stays_legible_on_each_theme(window, monkeypatch):  # noqa: F811
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    from soundexplorer_ui import theme
    from soundexplorer_ui.icons import icon

    browser = window.ucsBrowser
    symbol = browser.tabs.tabIcon(1)
    assert symbol.cacheKey() == browser.all_ucs.icon().cacheKey() == icon("ucs_wave", signal_checked=True).cacheKey()
    for name, palette in theme.PALETTES.items():
        monkeypatch.setattr(theme, "colors", palette)
        monkeypatch.setattr(theme, "signal", name == "signal")
        for state in (QIcon.Off, QIcon.On):
            image = symbol.pixmap(QSize(16, 16), 1., QIcon.Normal, state).toImage()
            assert image.pixelColor(0, 0).alpha() == 0
            row = [image.pixelColor(x, 8) for x in range(16)]
            # The center line must resolve the two sides of the ring and four wave bars.
            assert sum(a.alpha() < 128 <= b.alpha() for a, b in zip(row, row[1:])) == 6
            stroke = max(row, key=lambda color: color.alpha())
            if name == "signal" and state == QIcon.On:
                assert theme.contrast(stroke, theme.SIGNAL_ACCENT) >= 4.5
            elif name == "light":
                assert theme.contrast(stroke, palette.field) >= 4.5
            else:
                assert stroke.name() == "#ffffff"


def test_library_ucs_swaps_rows_once_without_moving_toolbar_or_inspector(window, tmp_path):  # noqa: F811
    w = window
    w.resize(1440, 900)
    wait_results(w, 0)
    w.db.upsert_many([dict(sample(tmp_path / f"metal{i}.wav"), cat="WEAPONS",
                           subcat="ARMOR" if i < 101 else "AXE") for i in range(152)])
    w._open_ucs()
    browser = w.ucsBrowser
    browser.library_ucs.click()
    until(lambda: browser.counts is not None)
    parent = browser.items["WEAPONS"]
    browser.choose(parent, 0)
    wait_results(w, 152)
    QApplication.processEvents()
    tree = browser.tree
    previous = w.tbl.model().rows
    resets = []
    w.tbl.model().modelReset.connect(lambda: resets.append(len(w.tbl.model().rows)))
    geometry = w.bAnalyzer.geometry(), w.infoPanel.geometry(), w.vSplit.sizes()
    visible = [parent.child(i) for i in range(parent.childCount()) if not parent.child(i).isHidden()]
    assert len(visible) == 2
    for item in visible * 2:
        tree.setCurrentItem(item)
        browser.choose(item, 0)
        assert w.tbl.model().rows is previous and w.cnt.text() == "152 files"
        assert tree.isVisible() and browser.notice.isHidden()
    until(lambda: not w._results.awaiting_results)
    QApplication.processEvents()
    assert resets == [51] and w.cnt.text() == "51 files"
    assert {row["name"] for row in w.tbl.model().rows} == {f"metal{i}.wav" for i in range(101, 152)}
    assert geometry == (w.bAnalyzer.geometry(), w.infoPanel.geometry(), w.vSplit.sizes())
    assert not w._results.ucs_wait.isActive()


def test_library_ucs_refresh_while_hidden_and_custom_categories(window, tmp_path):  # noqa: F811
    w = window
    w.resize(1300, 800)
    w._open_ucs()
    browser = w.ucsBrowser
    browser.library_ucs.click()
    until(lambda: browser.counts == {})
    browser.tabs.setCurrentIndex(0)
    w.ucs_mgr._save_custom({"ÉCHOS": [("Pièce", ""), ("Source", "ÉchoSRC")]})
    w.db.upsert_many([
        dict(sample(tmp_path / "room.wav"), cat="Échos", subcat="pièce"),
        dict(sample(tmp_path / "src.wav"), cateid="Échosrc"),
    ])
    assert not browser.isVisible() and browser._counts_pending
    w._open_ucs()
    until(lambda: browser.tree.isVisible())
    parent = browser.items["ÉCHOS"]
    assert parent.text(1) == "2" and parent.child(0).text(1) == "1"
    w._folder_filter = str(tmp_path / "unrelated")
    browser.choose(parent.child(0), 1)
    wait_results(w, 1)
    assert not w._folder_filter and w.tbl.model().rows[0]["name"] == "room.wav"
    w._collection_filter = w.coldb.create_collection("Empty")[0]
    browser.choose(parent, 1)
    wait_results(w, 2)
    assert w._collection_filter is None and parent.isExpanded()
    w.db.upsert(dict(sample(tmp_path / "new.wav"), cateid="ÉchoSRC"))
    browser.refresh_library()
    until(lambda: parent.text(1) == "3")
    assert parent.isExpanded() and parent.child(1).text(1) == "2"


def test_empty_library_ucs_and_category_without_children(window, tmp_path):  # noqa: F811
    w = window
    w.resize(1300, 800)
    w._open_ucs()
    browser = w.ucsBrowser
    browser.library_ucs.click()
    until(lambda: browser.counts == {})
    assert browser.notice.isVisible() and not browser.tree.isVisible()
    w.db.upsert(dict(sample(tmp_path / "source.wav"), cat="WEAPONS"))
    browser.refresh_library()
    until(lambda: browser.tree.isVisible())
    browser.set_view(browser.LIST)
    parent = browser.items["WEAPONS"]
    assert not parent.isHidden() and parent.text(1) == "1"
    browser.choose(parent, 0)
    wait_results(w, 1)
    assert not browser.tree.rootIndex().isValid()
