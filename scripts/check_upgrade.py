"""Exercise 2.0.14 -> working tree -> restored 2.0.14 using synthetic, disposable profiles."""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from contextlib import closing
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "47178c6186aece6b43e646e00fbd132c19ba1a60"


def _exercise(phase, source):
    # Separate interpreters prevent the old and current core from sharing imports.
    sys.path[:0] = [str(source), str(source / "src")]
    sys.modules["sounddevice"] = ModuleType("sounddevice")
    import numpy as np

    import soundexplorer as app
    from soundexplorer_core import __version__
    from soundexplorer_core.analysis import ANALYSIS_VERSION
    from soundexplorer_core.cache import AnalysisCache, WaveformCache, analysis_cache_key
    from soundexplorer_core.migration import migrate_legacy_data
    from soundexplorer_core.storage import CollectionsDB, DBManager, SearchHistoryDB, normalize_path

    if phase != "upgrade":
        assert __version__ == "2.0.14"
    paths = app.RUNTIME_PATHS
    profile = Path.cwd()
    for folder in (paths.config, paths.data, paths.transfer, paths.legacy, paths.logs, paths.cache):
        assert folder.is_relative_to(profile)
    report = migrate_legacy_data(paths)
    assert report.completed
    paths.ensure_writable_directories()
    media = profile.parent / "door.wav"
    transfer = paths.transfer / "export.wav"
    slot = {"name": "Doors F1", "hidden_columns": [4], "window_w": 1280}
    key = analysis_cache_key(media, ANALYSIS_VERSION, "check")
    cache = AnalysisCache(paths.cache / "analysis")
    waves = WaveformCache(paths.cache / "waveforms")
    envelope = np.array([[[-0.25, 0.5]]], dtype=np.float32)
    if phase == "seed":
        app.save_config(dict(app.load_config(), last_library="FX", show_glow_effect=False))
        app.save_layout_slot(0, slot)
        cache.put(key, {"duration": 0.01})
        waves.put(key, "detail", envelope)
        shutil.copyfile(media, transfer)
    cfg = app.load_config()
    assert cfg["last_library"] == "FX" and app.load_layout_slot(0) == slot
    assert transfer.read_bytes() == media.read_bytes()
    if phase == "upgrade":
        # V4 uses a fixed frequency reference. V3 caches must stay intact for rollback
        # and must never be returned for a V4 request.
        legacy_key = analysis_cache_key(media, 3, "check")
        assert legacy_key != key and cache.get(key) is None and waves.get(key, "detail") is None
        assert cache.get(legacy_key) == {"duration": 0.01}
        np.testing.assert_array_equal(waves.get(legacy_key, "detail"), envelope)
        cache.put(key, {"duration": 0.01})
        waves.put(key, "detail", envelope)
    assert cache.get(key) == {"duration": 0.01}
    np.testing.assert_array_equal(waves.get(key, "detail"), envelope)
    assert Path(app.get_db_dir(cfg)) == paths.data
    manager = DBManager(paths.data)
    collections = CollectionsDB(paths.data)
    history = SearchHistoryDB(paths.data)
    library = manager.create("FX") if phase == "seed" else manager.open(cfg["last_library"])
    with closing(manager._meta), closing(library.conn), closing(collections.conn), closing(history.conn):
        if phase == "seed":
            with library.conn:
                library.conn.execute(
                    "INSERT INTO files(path,name,title,descr,size) VALUES(?,?,?,?,?)",
                    (str(media), media.name, "Door", "Heavy impact", media.stat().st_size),
                )
            collections.create_collection("Doors")
            collections.add_to_collection(1, [str(media)])
            collections.set_favorite(media, True)
            history.add("impact", "FX", "", 1, 1)
        assert manager.list_libs() == ["Default DB", "FX"]
        assert [row["path"] for row in library.search("impact")] == [str(media)]
        assert collections.list_collections() == [(1, "Doors")]
        assert collections.get_collection_paths(1) == [str(media)]
        assert collections.get_favorites() == {normalize_path(media)}
        assert history.recent()[0][:5] == ("impact", "FX", "", 1, 1)
        for connection in (manager._meta, library.conn, collections.conn, history.conn):
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        if phase == "upgrade":
            assert report.skipped and cfg["reduce_motion"] and app.load_layout_slot() == slot
            assert app.save_layout_slot(None, {"name": "New auto-save"})
            assert app.save_config(dict(cfg, last_library="Default DB"))
            collections.set_favorite(media, False)
            assert app.load_layout_slot(0) == slot and not collections.get_favorites()
            manager.close_path_checks()
        else:
            assert not cfg["show_glow_effect"]
    print(f"{phase} passed. Checked two libraries, search, favorites, collection, history, layout, caches and export.")


def _snapshot(path):
    return {p.relative_to(path): hashlib.sha256(p.read_bytes()).digest() for p in path.rglob("*") if p.is_file()}


def _run(root, phase, source):
    profile = root / phase
    if phase == "seed":
        profile.mkdir()
    else:
        shutil.copytree(root / "seed", profile)
    env = dict(
        os.environ,
        SOUNDEXPLORER_DATA_HOME=str(profile / "runtime"),
        SOUNDEXPLORER_LEGACY_HOME=str(profile / "legacy"),
        SOUNDEXPLORER_TRANSFER_HOME=str(profile / "transfer"),
        QT_QPA_PLATFORM="offscreen",
    )
    command = (
        "import runpy,sys,pathlib; runpy.run_path(sys.argv[1])['_exercise'](sys.argv[2],pathlib.Path(sys.argv[3]))"
    )
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", command, str(Path(__file__).resolve()), phase, str(source)],
        cwd=profile,
        env=env,
        check=True,
        timeout=60,
    )


def main():
    with tempfile.TemporaryDirectory(prefix="SoundExplorer-upgrade-") as folder:
        root = Path(folder).resolve()
        old = root / "baseline"
        core = Path("src/soundexplorer_core")
        for name in (
            "soundexplorer.py",
            *(
                f"{core.as_posix()}/{module}.py"
                for module in (
                    "__init__",
                    "analysis",
                    "cache",
                    "metadata",
                    "migration",
                    "regions",
                    "runtime",
                    "storage",
                )
            ),
        ):
            content = subprocess.check_output(["git", "show", f"{BASELINE}:{name}"], cwd=ROOT)
            dest = old / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        media = root / "door.wav"
        with wave.open(str(media), "wb") as audio:
            audio.setparams((1, 2, 48000, 480, "NONE", ""))
            audio.writeframes(bytes(960))
        original = media.read_bytes()
        _run(root, "seed", old)
        before = _snapshot(root / "seed")
        _run(root, "upgrade", ROOT)
        _run(root, "rollback", old)
        assert _snapshot(root / "seed") == before and media.read_bytes() == original
        print(f"Unchanged original profile and media. Baseline {BASELINE[:12]}. No GUI or device opened.")


if __name__ == "__main__":
    main()
