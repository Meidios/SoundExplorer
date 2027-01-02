"""A query pasted between List and Create should select the same sources."""

from pathlib import Path
from threading import Event

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton, QScrollArea
from test_frontend import app_module, sample, until, wait_results, window  # noqa: F401

from soundexplorer_core.search_language import resolved_terms
from soundexplorer_core.storage import AudioFilters
from soundexplorer_core.studio import recording
from soundexplorer_core.take_query import split_take_query
from soundexplorer_core.terms import interpret
from soundexplorer_services.search import SearchRequest, run_search, search_clips
from soundexplorer_ui.i18n import set_language
from soundexplorer_ui.personal import terms
from soundexplorer_ui.search_controls import FilterDialog
from soundexplorer_ui.search_help import BILINGUAL_EXAMPLE, EXAMPLE, SearchHelp

QUERY = 'ice hit, fire hit，explosion,magic impact -"dark magic"'


@pytest.mark.parametrize("separator", [",", "，", " | ", " OR ", " ,，, "])
def test_groups_and_literals(separator):
    text = separator.join(['ice hit', '"fire, hit"', 'magic impact', '-"dark magic"', '-far'])
    groups, omitted, filters, fields = resolved_terms(text, AudioFilters(natural=True))
    assert groups == [[("ice", False), ("hit", False)], [("fire, hit", True)], [("magic", False), ("impact", False)]]
    assert omitted == ["dark magic", "far"] and not fields and filters == AudioFilters(natural=True)
    groups, omitted, _, _ = resolved_terms('ice hit,fire NOT "dark magic" -far', AudioFilters(any_term=True))
    assert groups == [[("ice", False)], [("hit", False)], [("fire", False)]] and omitted == ["dark magic", "far"]
    assert resolved_terms('ice-hit,fire hit NOT dark', AudioFilters(natural=True))[1] == ["dark"]


def test_quoted_filters_and_global_constraints():
    text = '"ice, cat:DRUM #tag take:2s @Red 3* hit",fire，#"metal hit",4*+|@红色,takes:>=2，take:200ms-1s'
    cleaned, takes = split_take_query(text)
    assert takes.count[0].value == 2 and takes.accepts(0, 500, 1000) and not takes.accepts(0, 100, 1000)
    assert [text[a:b] for (a, b), *_ in terms(text)] == ['#"metal hit"', "4*+", "@红色"]
    groups, omitted, _, fields = resolved_terms(cleaned + ' -path:"Old, Dry"，fmt:WAV', AudioFilters())
    assert groups == [[("ice, cat:DRUM #tag take:2s @Red 3* hit", True)], [("fire", False)]]
    assert not omitted
    assert fields == [(False, "personal", "metal hit"), (False, "rating", ">=4"), (False, "color", "Red"),
                      (True, "path", "Old, Dry"), (False, "fmt", "WAV")]


def test_combined_query_in_both_workspaces(window, tmp_path, monkeypatch):  # noqa: F811
    w = window
    wait_results(w, 0)
    w._settings.update(auto_play=False, reduce_motion=True)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, message: errors.append(message))
    expected = {"Ice_Short_Hit", "Fire Hit", "Explosion", "Magic_Impact", "Ice_Fire_Hit"}
    other = {"Fire", "Ice", "Hit", "Dark_Magic_Impact", "Ice-Hit-Dark-Magic", "Dark Magic Explosion", "Fire_Hit_Far"}
    for name in sorted(expected | other):
        path = tmp_path / f"{name}.wav"
        sf.write(path, np.linspace(-.3, .3, 4800), 48000)
        w.db.upsert(sample(path, .1))
    w.studio.annotate([str(tmp_path / "Fire_Hit_Far.wav")], tags="dark magic")
    w.studio.annotate([str(tmp_path / "Fire Hit.wav")], tags="metal hit", color="Red", rating=4)
    w.inp.setText(QUERY)
    wait_results(w, len(expected))
    assert {Path(r["path"]).stem for r in w.tbl.model().rows} == expected
    request = SearchRequest(w._databases(), text=QUERY + ',#"metal hit" @Red 4*+', workspace=w.coldb.path)
    assert [row["name"] for row in run_search(request, Event()).rows] == ["Fire Hit.wav"]
    clip = recording(str(tmp_path / "Fire Hit.wav"))
    w.studio.save([dict(clip, label=label) for label in ("Ice Hit", "Dark_Magic_Impact", "Light_Magic_Impact")])
    clips = search_clips(SearchRequest(w._databases(), text=QUERY, workspace=w.coldb.path), Event())
    assert [c["label"] for c in clips] == ["Ice Hit", "Light_Magic_Impact"]

    w.bCreate.click()
    view = w.createWorkspace
    p = view.params
    p.query.setText(QUERY)
    p.items.setValue(2)
    p.count.setValue(2)
    p.random.setChecked(False)
    view.generate()
    assert not errors and len(view.scenes) == 2
    assert {Path(row["path"]).stem for row in view.sources.pool} == expected
    p.advanced.click()
    p.item_fields[1].setText('fire hit，magic impact -"dark magic"')
    view.generate()
    assert not errors
    first, second = view.sources.item_pools
    assert {Path(row["path"]).stem for row in first} == expected
    assert {Path(row["path"]).stem for row in second} == {"Fire Hit", "Ice_Fire_Hit", "Magic_Impact"}
    assert w.inp.text() == QUERY and w.tbl.rowCount() == len(expected)


def test_suggestions_keep_previous_groups_and_minus(window, tmp_path):  # noqa: F811
    window.db.upsert(dict(sample(tmp_path / "Fire Hit.wav"), metadata_json='{"Keywords":"dark magic"}'))
    window.activateWindow()
    inp = window.inp
    inp.setFocus()
    until(inp.hasFocus)
    inp.setText("ice，fir")
    until(lambda: bool(inp._popup.findItems("ice，Fire", Qt.MatchExactly)))
    QTest.keyClick(inp, Qt.Key_Tab)
    assert inp.text() == "ice，Fire"
    inp.setText("ice，Fire -dar")
    until(lambda: bool(inp._popup.findItems('ice，Fire -"dark magic"', Qt.MatchExactly)))
    QTest.keyClick(inp, Qt.Key_Tab)
    assert inp.text() == 'ice，Fire -"dark magic"'


def test_chinese_help_copy_and_layout(window):  # noqa: F811
    w = window
    set_language("zh_CN")
    try:
        w.inp.setText("雨声")
        w.inp.findChild(QAction, "searchSyntax").trigger()
        guide = w.findChild(SearchHelp)
        text = " ".join(label.text() for label in guide.findChildren(QLabel))
        for fragment in ("支持直接输入中文", BILINGUAL_EXAMPLE, "中译英", "自然语言", "中英术语", EXAMPLE):
            assert fragment in text
        guide.findChild(QPushButton).click()
        assert QApplication.clipboard().text() == BILINGUAL_EXAMPLE and w.inp.text() == "雨声"
        guide.resize(435, 450)
        QApplication.processEvents()
        assert not guide.findChild(QScrollArea).horizontalScrollBar().maximum()
        guide.close()
    finally:
        set_language("en")


def test_chinese_help_examples(window, tmp_path):  # noqa: F811
    for name, duration, channels in (
        ("木头敲击", 1, 1), ("Wood_Hit", 1, 2), ("Wood_Loop", 3, 2),
        ("硬木头", 1, 2), ("Metal_Impact", 1, 2), ("金属撞击", 3, 1),
    ):
        window.db.upsert(dict(sample(tmp_path / (name + ".wav"), duration), ch=channels))

    def names(text, **settings):
        rows = window.db.iter_search(text, interactive=True, filters=AudioFilters(**settings))
        return {Path(row["path"]).stem for row in rows}

    assert names(BILINGUAL_EXAMPLE) == {"木头敲击", "Wood_Hit"}
    assert names("name:木头") == {"木头敲击", "硬木头"}
    assert names("金属撞击", translate=True) == {"Metal_Impact", "金属撞击"}
    assert names("2 秒以内的立体声金属撞击", natural=True) == {"Metal_Impact"}
    prompt = interpret("空心木块敲击")
    assert prompt.positive == "hollow wood block knocking" and not prompt.unknown


def test_search_help_is_shared_and_preserves_queries(window):  # noqa: F811
    w = window
    w.inp.setText("fire, ice")
    w.inp.findChild(QAction, "searchSyntax").trigger()
    guide = w.findChild(SearchHelp)
    assert guide.isVisible() and not guide.isModal()
    text = " ".join(label.text() for label in guide.findChildren(QLabel))
    for fragment in (EXAMPLE, "#foley", "@Red", "4*+", "catid:", "dur:", "take:", "takes:"):
        assert fragment in text
    guide.findChild(QPushButton).click()
    assert QApplication.clipboard().text() == EXAMPLE and w.inp.text() == "fire, ice"
    guide.resize(435, 450)
    QApplication.processEvents()
    assert not guide.findChild(QScrollArea).horizontalScrollBar().maximum()
    guide.close()
    w.bCreate.click()
    query = w.createWorkspace.params.query
    query.setText("explosion")
    query.findChild(QAction, "searchSyntax").trigger()
    assert guide.isVisible() and query.text() == "explosion" and len(w.findChildren(SearchHelp)) == 1
    guide.close()
    dialog = FilterDialog(AudioFilters(), w)
    dialog.query.findChild(QAction, "searchSyntax").trigger()
    assert dialog.findChild(SearchHelp).isVisible() and dialog.query.text() == w.inp.text()
    dialog.close()


def test_bilingual_terms_restrict_scope_and_detect_changed_sources(window, tmp_path):  # noqa: F811
    w = window
    wait_results(w, 0)
    paths = [tmp_path / name for name in ("wood.wav", "木块.wav", "snare.wav")]
    for path in paths:
        sf.write(path, np.ones(96) * .1, 48000)
        w.db.upsert(sample(path))
    w._refresh()
    wait_results(w, 3)
    w.bLocalSearch.click()
    dialog = w.local_search
    dialog.query.setText("木头")
    dialog.find.click()
    until(lambda: not dialog.running)
    assert {hit.asset.path for hit in dialog.hits} == set(map(str, paths[:2])), dialog.status.text()
    dialog.table.selectRow(next(i for i, h in enumerate(dialog.hits) if h.asset.path == str(paths[0])))
    assert dialog.hits[0].name_score
    paths[0].write_bytes(b"changed")
    dialog.listen.click()
    assert not dialog.hits
    dialog.filter.setText("name:snare")
    dialog.query.setText("军鼓")
    dialog.find.click()
    until(lambda: not dialog.running)
    assert [hit.asset.path for hit in dialog.hits] == [str(paths[2])]
    dialog.reject()


def test_attack_retains_multiple_senses():
    from soundexplorer_core.terms import lexical

    broad = interpret("Attack")
    assert all(lexical(broad, s) for s in ("音头", "攻击", "启动时间", "Attack"))
    assert interpret("压缩器 Attack").sense == "time"
    assert interpret("军鼓 Attack").sense == "onset"
    assert interpret("游戏 Attack").sense == "combat"
    assert not lexical(interpret("wood"), "Inglewood.wav")
