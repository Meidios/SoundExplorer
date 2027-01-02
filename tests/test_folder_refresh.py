"""Keep sibling roots visible during a delayed or failed library refresh."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from test_frontend import app_module, sample, until, window  # noqa: F401


@pytest.mark.parametrize("remove_selected", [True, False])
def test_remove_scan_root_keeps_other_tree_during_delayed_or_failed_refresh(
    window, app_module, tmp_path, monkeypatch, remove_selected  # noqa: F811
):
    tree = window.folderTree
    until(lambda: tree.topLevelItemCount() == 1)
    left, right = tmp_path / "Kit", tmp_path / "Kit II"
    paths = [left / "hit.wav", left / "room" / "tail.wav", right / "nested" / "hit.wav"]
    for path in paths:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"untouched")
    for root in (left, right):
        window.db.add_scan_root(str(root))
    window.db.upsert_many([sample(p) for p in paths])
    window.db.conn.commit()
    window._update_folder_tree()
    until(lambda: tree.topLevelItemCount() == 3)
    tree.topLevelItem(2).setExpanded(False)
    window._folder_filter = str(left if remove_selected else right)
    tree.setCurrentItem(tree.topLevelItem(1 if remove_selected else 2))
    old = window._folder_token
    monkeypatch.setattr(window._search, "request_folders", lambda *a: None)
    class Menu(app_module.QMenu):
        def exec(self, *args):
            return self.actions()[-1]

    monkeypatch.setattr(app_module, "QMenu", Menu)
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *a: pytest.fail(str(a[-1])))
    monkeypatch.setattr(app_module.QMessageBox, "question", lambda *a: app_module.QMessageBox.Yes)
    tree.scrollToItem(tree.topLevelItem(1))
    QApplication.processEvents()
    window._fld_ctx(tree.visualItemRect(tree.topLevelItem(1)).center())
    assert window.db.total_count() == 1
    assert window._folder_filter == ("" if remove_selected else str(right))
    assert all(p.read_bytes() == b"untouched" for p in paths)

    def check_tree():
        assert tree.topLevelItemCount() == 2
        assert tree.topLevelItem(0).text(0) == "All Files (1)"
        assert tree.topLevelItem(1).text(0) == "Kit II (1)"
        assert not tree.topLevelItem(1).isExpanded()
        assert tree.currentItem().data(0, Qt.UserRole) == window._folder_filter

    check_tree()
    window._folders_ready(old, {str(left): 2}, [str(left)])
    window._folders_ready(window._folder_token, None, [])
    check_tree()
    window._folders_ready(window._folder_token, window.db.get_dir_counts(), window.db.get_scan_roots())
    check_tree()
    tree.begin_refresh("another library")
    assert tree.topLevelItemCount() == 0
