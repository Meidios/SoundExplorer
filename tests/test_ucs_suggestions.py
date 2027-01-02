import sqlite3
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import Qt
from test_frontend import app_module, preview_output, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core import local_ucs
from soundexplorer_core.storage import METADATA_VERSION, AudioDatabase
from soundexplorer_services.term_search import Asset, Entry, revision

WOOD = ("WOOD", "IMPACT", "WOODImpt")
BIRD = ("BIRDS", "SONG", "BIRDSong")
CATALOG = (WOOD, BIRD)


def fixture(path, **fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, np.random.default_rng(4).normal(0, .2, 4800), 48000, subtype="FLOAT")
    info = path.stat()
    return dict(sample(path, .1), size=info.st_size, mtime_ns=info.st_mtime_ns, metadata_version=METADATA_VERSION,
                metadata_json='{"keywords":"keep"}', **fields)


def proposal(db, row):
    path = row["path"]
    return Entry(Asset(db.path, path), revision(path))


def apply(db, rows):
    return local_ucs.confirm(db, [(proposal(db, row), WOOD) for row in rows], CATALOG, METADATA_VERSION)


def test_batch_fts_refresh_reopen_undo_and_later_edit(tmp_path):
    rows = [fixture(tmp_path / str(i) / "same.wav") for i in range(3)]
    originals = [Path(r["path"]).read_bytes() for r in rows]
    path = str(tmp_path / "db")
    db = AudioDatabase(path)
    db.upsert_many(rows)
    assert not local_ucs.latest(db.conn)
    assert len(apply(db, rows[:2])) == 2
    first = local_ucs.latest(db.conn)
    assert first[1] == 2
    assert len(list(db.iter_search("catid:WOODImpt", interactive=True))) == len(db.search("WOODImpt")) == 2
    db.upsert_many(rows)
    assert len(list(db.iter_search("catid:WOODImpt", interactive=True))) == 2
    assert len(apply(db, rows[2:])) == 1
    assert local_ucs.undo(db.conn, first) == 0
    db.conn.close()
    db = AudioDatabase(path)
    assert local_ucs.undo(db.conn, local_ucs.latest(db.conn)) == 1
    assert not db.get_by_path(rows[2]["path"])["cateid"]
    db.update_metadata(rows[0]["path"], {"category": "HUMAN"})
    assert not local_ucs.undo(db.conn, first)
    assert local_ucs.undo(db.conn, local_ucs.latest(db.conn)) == 1
    assert db.get_by_path(rows[0]["path"])["category"] == "HUMAN"
    assert not local_ucs.latest(db.conn)
    assert not db.get_by_path(rows[1]["path"])["cateid"]
    assert db.get_by_path(rows[1]["path"])["metadata_json"] == rows[1]["metadata_json"]
    assert originals == [Path(r["path"]).read_bytes() for r in rows]
    db.conn.close()


def test_guard_and_atomic_rollback(tmp_path):
    db = AudioDatabase(str(tmp_path / "db"))
    rows = [fixture(tmp_path / f"{i}.wav") for i in range(8)]
    rows[0]["cat"] = "A"
    rows[1]["subcat"] = "B"
    rows[2]["cateid"] = "C"
    rows[3]["metadata_version"] = 0
    rows[4]["mtime_ns"] -= 1
    db.upsert_many(rows)
    decisions = [(proposal(db, r), WOOD) for r in rows]
    Path(rows[5]["path"]).write_bytes(b"replaced")
    decisions[6] = (decisions[6][0], ("?", "?", "?"))
    decisions[7] = (Entry(Asset("another", rows[7]["path"]), decisions[7][0].stamp), WOOD)
    assert not local_ucs.confirm(db, decisions, CATALOG, METADATA_VERSION)
    assert not local_ucs.latest(db.conn)
    db.conn.execute("""CREATE TRIGGER fail_last BEFORE UPDATE OF category ON files WHEN NEW.name='7.wav'
                       BEGIN SELECT RAISE(ABORT,'test'); END""")
    with pytest.raises(sqlite3.Error):
        apply(db, rows[6:])
    assert not local_ucs.latest(db.conn)
    assert not list(db.iter_search("catid:WOODImpt", interactive=True))
    db.conn.close()


def test_new_source_or_embedded_metadata_supersedes_review(tmp_path):
    db = AudioDatabase(str(tmp_path / "db"))
    rows = [fixture(tmp_path / f"{n}.wav") for n in range(3)]
    db.upsert_many(rows)
    apply(db, rows)
    rows[0]["cateid"] = "Vendor"
    rows[1]["mtime_ns"] += 1
    db.upsert_many(rows[:2])
    db.conn.execute("DELETE FROM files WHERE path=?", (rows[2]["path"],))
    db.conn.commit()
    assert not local_ucs.latest(db.conn)
    assert db.get_by_path(rows[0]["path"])["cateid"] == "Vendor"
    assert not db.get_by_path(rows[1]["path"])["cateid"]
    db.conn.close()


def open_review(w, root, monkeypatch, rows):
    wait_results(w, 0)
    w._settings["auto_play"] = False
    w.db.upsert_many(rows)
    w._refresh()
    wait_results(w, len(rows))
    w.ucsBrowser.review.click()
    return w.ucs_review


def test_review_default_off_change_choice_save_and_reopen(window, tmp_path, monkeypatch, preview_output):  # noqa: F811
    w = window
    rows = [fixture(tmp_path / f"{i}.wav") for i in range(5)]
    rows[2]["subcat"] = "vendor"
    rows[3]["cat"] = "vendor"
    rows[4]["cateid"] = "vendor"
    dlg = open_review(w, tmp_path, monkeypatch, rows)
    dlg.generate.click()
    until(lambda: not dlg.running)
    assert len(dlg.items) == 2, dlg.status.text()
    assert not dlg.checked() and not dlg.save.isEnabled() and not dlg.undo.isEnabled()
    assert dlg.table.item(0, 1).data(Qt.UserRole) is None
    dlg.table.selectRow(0)
    wanted = next(i for i, e in enumerate(dlg.catalog) if e[2] == "MUSCPerc")
    dlg.manual.setCurrentIndex(wanted)
    dlg.replace.click()
    dlg.table.item(0, 0).setCheckState(Qt.Checked)
    assert dlg.checked() == [0]
    monkeypatch.setattr(dlg, "ask", lambda text: False)
    dlg.save.click()
    assert not list(w.db.iter_search("catid:MUSCPerc", interactive=True))
    monkeypatch.setattr(dlg, "ask", lambda text: True)
    dlg.save.click()
    assert len(list(w.db.iter_search("catid:MUSCPerc", interactive=True))) == 1, dlg.status.text()
    assert len(dlg.items) == 1 and not dlg.checked()
    assert dlg.undo.isEnabled() and not dlg.save.isEnabled()
    dlg.reject()
    w.ucsBrowser.review.click()
    assert dlg.undo.isEnabled()
    dlg.undo.click()
    assert not list(w.db.iter_search("catid:MUSCPerc", interactive=True)) and not dlg.undo.isEnabled()
    w.inp.setText("new scope")
    until(lambda: dlg.session is None)


def test_paging_rechecks_changed_tags_and_preserves_unchecked(window, tmp_path, monkeypatch):  # noqa: F811
    rows = [fixture(tmp_path / f"{i:03}.wav") for i in range(102)]
    dlg = open_review(window, tmp_path, monkeypatch, rows)
    dlg.generate.click()
    until(lambda: not dlg.running)
    assert len(dlg.items) == 100 and len(dlg.remaining) == 2, dlg.status.text()
    first = dlg.items[0].asset.path
    later = dlg.remaining[0].path
    window.db.update_metadata(later, {"subcategory": "manual"})
    dlg.more.click()
    until(lambda: not dlg.running)
    assert not window.db.get_by_path(first)["category"]
    assert window.db.get_by_path(later)["subcategory"] == "manual"
    assert not local_ucs.latest(window.db.conn)
    dlg.reject()
