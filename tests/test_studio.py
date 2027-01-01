import sqlite3
import struct
from threading import Event
from unittest.mock import Mock

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core.maintenance import audit, changed_roots, duplicate_groups, relocate, snapshot
from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata, write_metadata
from soundexplorer_core.storage import CollectionsDB, DBManager, SearchHistoryDB, normalize_path
from soundexplorer_core.studio import Studio, cue_regions, recording
from soundexplorer_services.delivery import ExportOptions, export_take
from soundexplorer_services.file_tasks import MetadataTask
from soundexplorer_services.search import SearchRequest, run_search
from soundexplorer_ui.metadata_tools import metadata_plan, read_csv


def test_clip_database_reopen_edits_and_cue_labels(tmp_path):
    path = tmp_path / "track.wav"
    sf.write(path, np.zeros(16000), 8000)
    cue = struct.pack("<I", 2)
    for i in (1, 2):
        cue += struct.pack("<II4sIII", i, 0, b"data", 0, 0, i * 2000)
    labels = b"adtl" + struct.pack("<4sII4s", b"labl", 8, 1, b"hit\0")
    labels += struct.pack("<4sIII", b"ltxt", 8, 1, 1000)
    body = path.read_bytes()
    body += b"cue " + struct.pack("<I", len(cue)) + cue + b"LIST" + struct.pack("<I", len(labels)) + labels
    path.write_bytes(body[:4] + struct.pack("<I", len(body) - 8) + body[8:])
    picks = list(cue_regions(recording(path)))
    assert picks[0]["label"] == "hit" and picks[0]["end"] == 3000
    assert picks[1]["start"] == 4000 and picks[1]["end"] == 16000
    db = tmp_path / "workspace.db"
    with sqlite3.connect(db) as conn:
        store = Studio(conn)
        store.save(picks)
        saved = list(store.picks())
        store.save([dict(saved[0], favorite=True, tags="wood", rating=5)], replace_ids=[saved[0]["id"]])
    conn.close()
    with sqlite3.connect(db) as conn:
        reopened = Studio(conn)
        assert len(list(reopened.picks())) == 2
        assert next(reopened.picks(query="wood", starred=True))["rating"] == 5
    conn.close()


def test_clip_batch_delete_rolls_back_when_a_selected_clip_changes(tmp_path):
    path = tmp_path / "takes.wav"
    sf.write(path, np.zeros(16000), 8000)
    db = CollectionsDB(str(tmp_path))
    try:
        store = Studio(db.conn)
        take = recording(path)
        store.save([take])
        store.save([take], store.create("Scene"))
        selected = list(store.picks(None))
        changed = dict(selected[1], label="Revised")
        store.save([changed], changed["bin"], replace_ids=[changed["id"]])
        with pytest.raises(ValueError, match="Clips changed"):
            store.delete_clips(selected)
        assert list(store.picks(None)) == [selected[0], changed]
    finally:
        db.conn.close()


def test_batch_transfer_speed_gain_reverse_metadata_and_cancellation(tmp_path):
    path = tmp_path / "take.wav"
    out = tmp_path / "export"
    wave = np.linspace(0.05, 0.7, 192000, dtype="float32")
    sf.write(path, np.column_stack((wave, -wave)), 96000, subtype="FLOAT")
    assert write_metadata(path, MetadataPatch(description="test", library="Studio")).success
    original = path.read_bytes()
    take = dict(recording(path), start=2000, end=160000, anchor=2500, speed=0.5, reverse=True)
    options = ExportOptions(rate=48000, subtype="FLOAT", channels="Channel 2", reverse=True, speed=True,
                            gain_mode="Peak", target=-6, fade_in=2, fade_out=3, metadata="Selected fields",
                            fields="description", pre=10, post=15)
    target = export_take(take, out, 1, options, lambda: False)
    assert target.name == "take_001.wav"
    audio, rate = sf.read(target)
    assert rate == 48000 and len(audio) == 158000 + 960 + 1440
    assert np.min(audio) == pytest.approx(-(10 ** (-6 / 20)), abs=1e-5)
    assert audio[0] == audio[-1] == 0 and audio[1000] < audio[-1000]
    assert read_audio_metadata(target).description == "test"
    assert not read_audio_metadata(target).library
    options = ExportOptions(rate=48000, subtype="FLOAT", gain_mode="LUFS", target=-24)
    duplicate = export_take(take, out, 1, options, lambda: False)
    assert duplicate != target and sf.info(duplicate).frames == 79000
    with pytest.raises(InterruptedError):
        export_take(take, out, 3, options, lambda: True)
    assert path.read_bytes() == original and len(list(out.iterdir())) == 2


@pytest.fixture
def catalog(tmp_path):
    root = tmp_path / "index"
    manager = DBManager(root)
    lib = manager.open("Default DB")
    shared = CollectionsDB(root)
    log = SearchHistoryDB(root)
    worker = Mock()
    worker.isInterruptionRequested.return_value = False
    try:
        yield lib, shared, Studio(shared.conn), log, worker
    finally:
        lib.conn.close()
        shared.conn.close()
        log.conn.close()
        manager.close_path_checks()
        manager._meta.close()


def index_audio(db, path):
    info = sf.info(path)
    stat = path.stat()
    db.upsert(dict(path=str(path), name=path.name, fmt=info.format, dur=info.duration, size=stat.st_size,
                   rate=info.samplerate, ch=info.channels, bits="16", mtime_ns=stat.st_mtime_ns,
                   loudness_rms=-20, brightness=30, harmonicity=30, noisiness=30))


def test_smart_search_history_and_visibility(tmp_path, catalog):
    db, shared, studio, log, worker = catalog
    paths = [tmp_path / f"hit_{i}.wav" for i in range(3)]
    for path in paths:
        sf.write(path, np.zeros(1600), 8000)
        index_audio(db, path)
    studio.annotate(paths[:2], 5, "Red", "拟音 metal", False)
    studio.annotate(paths[2:], hidden=True)
    studio.annotate(paths[:1], color="Blue")
    studio.record("Audition", paths[0])
    studio.record("Export", paths[1], "Battle")

    def matches(query):
        request = SearchRequest((db.path,), text=query, workspace=shared.path)
        return [row["path"] for row in run_search(request, Event()).rows]

    assert matches("hit") == list(map(str, paths[:2]))
    assert matches("added:7d rating:>=4 personal:拟音 color:blue used:no heard:yes") == [str(paths[0])]
    assert matches("color:Red used:yes heard:no missing:ucs") == [str(paths[1])]
    assert matches("hidden:yes") == [str(paths[2])]
    assert len(matches("hidden:all -rating:0")) == 2
    studio.save_query("Unheard", dict(search_text="heard:no"))
    assert matches(studio.queries()["Unheard"]["search_text"]) == [str(paths[1])]
    studio.record("Audition", paths[1])
    assert not matches(studio.queries()["Unheard"]["search_text"])


def test_personal_search_shortcuts_across_libraries(tmp_path, catalog):
    from soundexplorer_core.storage import AudioDatabase

    db, shared, studio, _, _ = catalog
    other = AudioDatabase(str(tmp_path / "second.db"))
    paths = [tmp_path / name for name in ("impact_金属.wav", "knock.wav", "metal.wav", "Écho.wav")]
    try:
        for i, path in enumerate(paths):
            sf.write(path, np.zeros(1000), 8000)
            index_audio(db if i < 2 else other, path)
        index_audio(other, paths[0])
        studio.annotate(paths[:1], 4, "Red", "metal, heavy hit")
        studio.annotate(paths[1:2], 3, "Blue", "Metal, 备用")
        studio.annotate(paths[3:], 5, "Purple", "Éclair")

        def matches(text, **kwargs):
            query = SearchRequest((db.path, other.path), text=text, workspace=shared.path, **kwargs)
            return [row["path"] for row in run_search(query, Event()).rows]

        first, second, third, fourth = map(str, paths)
        assert set(matches("metal")) == {first, second, third}
        assert matches("impact metal") == [first]
        assert set(matches("knock | heavy")) == {first, second}
        assert matches("impact -metal") == []
        assert matches("metal -#metal") == [third]
        assert matches('heavy #"heavy hit" @红色 4星以上') == [first]
        assert matches("#metal 4*+ @red") == matches("personal:metal rating:>=4 color:Red") == [first]
        assert matches("3星以下 @blue @Red") == [second]
        assert matches("未评分") == [third]
        assert matches("éclair 5星") == [fourth]
        assert matches("metal", sort_field="rating", descending=True) == [first, second, third]
        assert matches("#metal", collection=(second,)) == [second]
        studio.save_query("Favorites", dict(search_text="#metal 4*+ @red"))
        assert matches(studio.queries()["Favorites"]["search_text"]) == [first]
        assert not run_search(SearchRequest((db.path,), text="metal"), Event()).rows
    finally:
        other.conn.close()


def test_watch_duplicates_relink_transaction_and_snapshot(tmp_path, catalog):
    db, shared, studio, log, worker = catalog
    old, new = tmp_path / "旧库", tmp_path / "New"
    old.mkdir()
    new.mkdir()
    path = old / "source.wav"
    sf.write(path, np.linspace(-0.2, 0.2, 4800), 48000)
    db.add_scan_root(str(old))
    assert changed_roots(db.conn, {".wav"}, Event()) == [str(old)]
    index_audio(db, path)
    assert changed_roots(db.conn, {".wav"}, Event()) == []
    for name in ("copy.wav", "tagged.wav"):
        duplicate = old / name
        duplicate.write_bytes(path.read_bytes())
        if name == "tagged.wav":
            assert write_metadata(duplicate, MetadataPatch(keywords="metal")).success
        index_audio(db, duplicate)
    for mode, size in (("File", 2), ("PCM", 3), ("Similar", 3)):
        groups, errors = duplicate_groups((db.path, db.path), mode, worker)
        assert not errors and len(groups) == 1 and len(groups[0]) == size
    group, _ = shared.create_collection("Project")
    shared.add_to_collection(group, [str(path)])
    shared.set_favorite(str(path), True)
    studio.save([recording(path)])
    studio.annotate([path], 4)
    studio.record("Export", path)
    studio.save_query("Test", dict(folder_filter=str(old)))
    log.add("source", "Default DB", str(old), None, 1)
    dest = new / path.name
    dest.write_bytes(path.read_bytes())
    with pytest.raises((RuntimeError, OSError)):
        relocate(db.path, shared.path, old, new, worker)
    assert db.get_by_path(str(path)) and not db.get_by_path(str(dest))
    assert shared.get_favorites() == {normalize_path(path)}
    for other in old.glob("*.wav"):
        (new / other.name).write_bytes(other.read_bytes())
    old.rename(tmp_path / "offline")
    assert len(audit(db.path, worker)[1]) == 3
    assert changed_roots(db.conn, {".wav"}, Event()) == []
    assert relocate(db.path, shared.path, old, new, worker) == 3
    assert db.get_scan_roots() == [str(new)]
    assert log.recent()[0][2] == str(new)
    assert studio.queries()["Test"]["folder_filter"] == str(new)
    assert shared.get_favorites() == {normalize_path(dest)}
    assert shared.get_collection_paths(group) == [str(dest)]
    assert next(studio.picks())["path"] == str(dest)
    assert not audit(db.path, worker)[1]
    assert len(run_search(SearchRequest((db.path,), text="rating:4 used:yes", workspace=shared.path), Event()).rows) == 1
    backup = tmp_path / "backup"
    snapshot(tmp_path / "index", backup, worker)
    restored = tmp_path / "restore"
    snapshot(backup, restored, worker)
    copied = CollectionsDB(restored)
    assert copied.get_favorites() == {normalize_path(dest)}
    assert next(Studio(copied.conn).picks())["path"] == str(dest)
    copied.conn.close()


@pytest.mark.parametrize("extension", ["wav", "flac"])
def test_metadata_batch_preview_csv_and_keyword_index(tmp_path, catalog, extension):
    db, shared, studio, log, worker = catalog
    source = tmp_path / f"METL_撞击.{extension}"
    sf.write(source, np.linspace(-0.5, 0.5, 1024), 48000)
    original = sf.read(source)[0]
    path = str(source)
    index_audio(db, source)

    def apply(mode, pattern="", value="", csv=""):
        changes, diff = metadata_plan([path], mode, "keywords", pattern, value, csv, worker)
        if mode != "Export CSV":
            assert diff
            task = MetadataTask([(path, db.path)], {}, changes=changes)
            task.run()
            assert task.written == 1, task.failures

    apply("Parse filename", r"(?P<cateid>[^_]+)_(?P<title>.+)")
    apply("Append", "metal, hit, metal")
    apply("Regex", "hit$", "strike")
    assert read_audio_metadata(path).keywords == "metal, strike"
    assert read_audio_metadata(path).title == "撞击"
    assert run_search(SearchRequest((db.path,), "tag:strike"), Event()).rows
    file = tmp_path / "tags.csv"
    apply("Export CSV", csv=file)
    assert read_csv(file)[normalize_path(path)]["cateid"] == "METL"
    apply("Remove", "metal, strike")
    assert not read_audio_metadata(path).keywords
    apply("Import CSV", csv=file)
    assert read_audio_metadata(path).keywords == "metal, strike"
    np.testing.assert_array_equal(sf.read(path)[0], original)
