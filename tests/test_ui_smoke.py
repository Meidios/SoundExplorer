from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import soundfile as sf
from PySide6.QtCore import QItemSelectionModel


def test_main_window_starts_headless(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_TRANSFER_HOME", str(tmp_path / "transfer"))
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(legacy))
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_app", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = module.QApplication.instance() or module.QApplication([])
    window = module.MainWindow()
    application.processEvents()
    assert window.windowTitle() == "SoundExplorer"
    assert Path(module._config_path()).parent == tmp_path / "runtime" / "config"
    window.close()


def test_table_model_exposes_large_results_lazily(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_table", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = module.QApplication.instance() or module.QApplication([])
    model = module.FileTableModel(module.MainWindow.COLS)
    rows = [{"path": f"C:/audio/{index}.wav", "name": f"{index}.wav"} for index in range(100_000)]
    model.set_rows(rows)
    assert len(model.rows) == 100_000
    assert model.rowCount() == 500
    assert model.canFetchMore(module.QModelIndex())

    positive, negative = module._waveform_arrays([[0.8, -0.2], [0.1, -0.9]])
    assert [round(float(value), 3) for value in positive] == [0.8, 0.9]
    assert [round(float(value), 3) for value in negative] == [-0.8, -0.9]
    channels = module._waveform_channel_arrays(
        [[[0.8, -0.2], [0.1, -0.9]], [[0.3, -0.7], [0.6, -0.1]]]
    )
    assert len(channels) == 2
    assert [round(float(value), 3) for value in channels[0][0]] == [0.8, 0.9]
    assert [round(float(value), 3) for value in channels[1][0]] == [0.7, 0.6]

    source = np.zeros(240, dtype=np.float32)
    source[120] = 1.0
    upsampled = module._waveform_amplitude_for_pixels(source, -source, 960)
    downsampled = module._waveform_amplitude_for_pixels(source, -source, 60)
    assert len(upsampled) == 960
    assert len(downsampled) == 60
    assert float(np.max(upsampled)) > 0.8
    assert float(np.max(downsampled)) == 1.0

    waveform = module.Waveform()
    waveform.resize(960, 160)
    waveform.load_summary([[[0.8, -0.2], [0.1, -0.9]], [[0.3, -0.7], [0.6, -0.1]]], 48_000, 1.0)
    first_layer = waveform._render_waveform_layer()
    first_key = first_layer.cacheKey()
    waveform.set_pos(0.5)
    assert waveform._render_waveform_layer().cacheKey() == first_key
    waveform.set_waveform([[[0.5, -0.5], [0.2, -0.2]], [[0.4, -0.4], [0.1, -0.1]]])
    assert waveform._render_waveform_layer().cacheKey() != first_key

    source_path = tmp_path / "prefetch.wav"
    sf.write(source_path, np.column_stack((source, -source)), 48_000, subtype="FLOAT")
    received = []
    worker = module.FastWaveformWorker([str(source_path)], 120)
    worker.waveformReady.connect(lambda _path, envelope: received.append(envelope))
    worker.run()
    assert len(received) == 1
    assert len(received[0]) == 2
    assert all(len(channel) == 120 for channel in received[0])
    waveform.close()
    application.processEvents()


def test_file_table_drag_contains_every_selected_audio_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_drag", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = module.QApplication.instance() or module.QApplication([])

    paths = [tmp_path / f"selected-{index}.wav" for index in range(3)]
    for path in paths:
        path.write_bytes(b"audio")
    table = module.FileTable()
    table.setColumnCount(len(module.MainWindow.COLS))
    table.set_rows([{"path": str(path), "name": path.name} for path in paths])
    selection = table.selectionModel()
    flags = QItemSelectionModel.Select | QItemSelectionModel.Rows
    for row in range(len(paths)):
        selection.select(table.model().index(row, 0), flags)

    selected = table._selected_drag_paths()
    mime = table._mime_for_paths(selected)
    assert selected == [str(path) for path in paths]
    assert [Path(url.toLocalFile()) for url in mime.urls()] == paths
    assert mime.text().splitlines() == selected
    table.close()
    application.processEvents()


def test_audio_systems_only_include_portaudio_output_devices(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_devices", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    devices = [
        {"name": "ASIO Out", "max_output_channels": 2, "hostapi": 0},
        {"name": "ASIO Input", "max_output_channels": 0, "hostapi": 0},
        {"name": "Speakers", "max_output_channels": 2, "hostapi": 1},
    ]
    host_apis = [
        {"name": "Vendor ASIO", "devices": [0, 1], "default_output_device": 0},
        {"name": "Windows WASAPI", "devices": [2], "default_output_device": 2},
    ]
    monkeypatch.setattr(module.sd, "query_devices", lambda: devices)
    monkeypatch.setattr(module.sd, "query_hostapis", lambda: host_apis)

    systems = module._build_audio_systems()

    assert [(name, kind) for _, name, kind, _ in systems] == [("ASIO", "asio"), ("WASAPI", "wasapi")]
    assert [[device[1] for device in system[3]] for system in systems] == [["ASIO Out"], ["Speakers"]]
    assert "_get_asio_registry_drivers" not in source.read_text(encoding="utf-8")


def test_local_scan_indexes_headers_before_decoding_and_reuses_analysis_read(tmp_path: Path, monkeypatch) -> None:
    import json
    from unittest.mock import MagicMock

    from soundexplorer_core.analysis import waveform_envelope
    from soundexplorer_core.metadata import MetadataPatch, write_metadata
    from soundexplorer_services import workers

    folder = tmp_path / "scan"
    folder.mkdir()
    wave = folder / "tagged.wav"
    samples = np.random.default_rng(7).uniform(-0.9, 0.9, (4800, 2)).astype(np.float32)
    sf.write(wave, samples, 48000, subtype="FLOAT")
    assert write_metadata(wave, MetadataPatch(title="Glass strike", category="GLASS")).success
    content = wave.read_bytes()
    for i in range(250):
        (folder / f"{i}.wav").write_bytes(content)
    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    try:
        decoder = MagicMock(side_effect=AssertionError("unexpected foreground decode"))
        original = workers.read_wave_index
        probes = MagicMock(wraps=original)
        with monkeypatch.context() as patch:
            patch.setattr(workers, "read_wave_index", probes)
            patch.setattr(sf, "SoundFile", decoder)
            patch.setattr(workers, "compute_features_v2", decoder)
            for updated in (251, 0):
                summaries = []
                scanner = workers.Scanner([str(folder)], db)
                scanner.done.connect(summaries.append)
                scanner.run()
                assert summaries[0]["updated"] == updated and summaries[0]["failed"] == 0
                assert summaries[0]["skipped"] == 251 - updated
            decoder.assert_not_called()
            assert probes.call_count == 251
        assert len(db.search('"glass strike"')) == 251
        row = db.get_by_path(str(wave))
        assert row["category"] == "GLASS" and row["duration"] == 0.1 and row["bits"] == "FLOAT"
        assert row["analysis_state"] == "pending" and row["waveform_data"] == "[]"

        coordinator = workers.AnalysisCoordinator(db.path)
        coordinator.prioritize([str(wave)])
        heads, fast = [], []
        coordinator.headReady.connect(lambda path, data, rate: heads.append((path, data, rate)))
        coordinator.fastReady.connect(lambda path, peaks: fast.append((path, peaks)))
        coordinator.fastReady.connect(lambda *_: coordinator.cancel())
        reads = MagicMock(wraps=sf.SoundFile)
        monkeypatch.setattr(sf, "SoundFile", reads)
        coordinator.run()
        reads.assert_called_once_with(str(wave))
        row = db.get_by_path(str(wave))
        assert row["analysis_state"] == "ready" and len(db.pending_analysis()) == 250
        assert json.loads(row["waveform_data"]) == [list(pair) for pair in waveform_envelope(samples, 240)]
        assert heads[0][0] == str(wave) and heads[0][2] == 48000
        np.testing.assert_array_equal(heads[0][1], samples)
        assert fast[0][0] == str(wave) and fast[0][1].shape == (2, 1200, 2)
    finally:
        db.conn.close()


def test_local_scan_uses_decoder_headers_for_other_formats(tmp_path: Path, monkeypatch) -> None:
    from soundexplorer_services import workers

    sources = {}
    for filename, fmt, subtype in (
        ("voice.wav", "WAV", "ULAW"),
        ("voice.flac", "FLAC", "PCM_24"),
        ("voice.aif", "AIFF", "PCM_16"),
        ("voice.aiff", "AIFF", "PCM_24"),
        ("voice.mp3", "MP3", "MPEG_LAYER_III"),
    ):
        path = tmp_path / filename
        sf.write(path, np.zeros((4800, 2)), 48000, format=fmt, subtype=subtype)
        sources[path] = sf.info(path)

    def unexpected_read(*args, **kwargs):
        raise AssertionError("Sample reads belong to background analysis.")

    db = workers.AudioDatabase(str(tmp_path / "library.db"))
    try:
        monkeypatch.setattr(sf.SoundFile, "read", unexpected_read)
        workers.Scanner([str(tmp_path)], db).run()
        for source, info in sources.items():
            row = db.get_by_path(str(source))
            assert row["analysis_state"] == "pending" and row["bits"] == info.subtype
            assert (row["duration"], row["rate"], row["channels"]) == (info.duration, info.samplerate, info.channels)
    finally:
        db.conn.close()


def test_network_scan_is_progressive_and_skips_unchanged_audio(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import MagicMock

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_network_scan", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = module.QApplication.instance() or module.QApplication([])

    root = tmp_path / "network-library"
    root.mkdir()
    paths = [root / f"kick-{index}.wav" for index in range(3)]
    for index, path in enumerate(paths):
        samples = np.zeros(48_000, dtype=np.float32)
        samples[index * 100] = 0.5
        sf.write(path, samples, 48_000, subtype="PCM_16")

    database = module.AudioDatabase(str(tmp_path / "library.db"))
    monkeypatch.setattr(module.workers, "is_network_path", lambda _path: True)
    probes = MagicMock(wraps=module.workers.read_wave_index)
    monkeypatch.setattr(module.workers, "read_wave_index", probes)
    batches = []
    summaries = []
    scanner = module.Scanner([str(root)], database)
    scanner.batchReady.connect(batches.append)
    scanner.done.connect(summaries.append)
    decoder = MagicMock(side_effect=AssertionError("unexpected foreground decode"))
    with monkeypatch.context() as patch:
        patch.setattr(sf, "SoundFile", decoder)
        patch.setattr(module.workers, "compute_features_v2", decoder)
        scanner.run()
    decoder.assert_not_called()
    assert probes.call_count == 3
    assert summaries[-1]["network"] is True
    assert summaries[-1]["discovered"] == 3
    assert summaries[-1]["updated"] == 3
    assert batches
    assert all(database.get_by_path(str(path))["waveform_data"] == "[]" for path in paths)
    assert all(database.get_by_path(str(path))["analysis_state"] == "pending" for path in paths)
    database.update_metadata(str(paths[0]), {"title": "Metal impact", "descr": "Heavy door"})
    database.update_metadata(str(paths[1]), {"title": "Glass break", "descr": "Sharp debris"})
    assert [Path(row["path"]) for row in database.search('"metal impact"')] == [paths[0]]
    assert [Path(row["path"]) for row in database.search("metal | glass -break")] == [paths[0]]
    assert [Path(row["path"]) for row in database.search_by_paths(paths, "glass")] == [paths[1]]

    probes.reset_mock()
    scanner = module.Scanner([str(root)], database)
    scanner.done.connect(summaries.append)
    with monkeypatch.context() as patch:
        patch.setattr(module.AudioDatabase, "queue_analysis", decoder)
        scanner.run()
    decoder.assert_not_called()

    assert summaries[-1]["skipped"] == 3
    assert summaries[-1]["updated"] == 0
    probes.assert_not_called()

    reads = MagicMock(wraps=sf.SoundFile)
    heads, fast = [], []
    pause = module.threading.Event()
    pause.set()
    coordinator = module.AnalysisCoordinator(database.path, pause)
    coordinator.headReady.connect(lambda path, data, rate: heads.append((path, data, rate)))
    coordinator.fastReady.connect(lambda path, peaks: fast.append((path, peaks)))
    with monkeypatch.context() as patch:
        patch.setattr(sf, "SoundFile", reads)
        coordinator.start()
        module.time.sleep(0.1)
        assert coordinator.isRunning()
        reads.assert_not_called()
        pause.clear()
        assert coordinator.wait(10_000)
    application.processEvents()
    assert sorted(Path(call.args[0]) for call in reads.call_args_list) == paths
    assert len(heads) == len(fast) == len(paths)
    assert all(data.shape == (12_000, 1) and rate == 48_000 for _, data, rate in heads)
    assert all(peaks.shape == (1, module.MAIN_FAST_WAVEFORM_BINS, 2) for _, peaks in fast)
    assert all(database.get_by_path(str(path))["analysis_state"] == "ready" for path in paths)
    assert all(database.get_by_path(str(path))["waveform_data"] != "[]" for path in paths)

    target = paths[0]
    database.conn.execute(
        "UPDATE files SET analysis_state='pending', analysis_version=0 WHERE path=?",
        (str(target),),
    )
    database.conn.commit()
    original_sound_file = module.sf.SoundFile
    open_count = 0

    def tracked_sound_file(path, *args, **kwargs):
        nonlocal open_count
        if Path(path) == target:
            open_count += 1
        return original_sound_file(path, *args, **kwargs)

    monkeypatch.setattr(module.sf, "SoundFile", tracked_sound_file)
    pause.set()
    details = []
    coordinator = module.AnalysisCoordinator(
        database.path,
        pause,
        {"enable_spectral_colors": False, "enable_region_detection": False},
    )
    coordinator.prioritize([str(target)])
    coordinator.detailReady.connect(lambda path, envelope: details.append((path, envelope)))
    coordinator.start()
    module.time.sleep(0.1)
    assert coordinator.provides_preview(str(target))
    assert open_count == 0
    pause.clear()
    assert coordinator.wait(10_000)
    application.processEvents()
    assert open_count == 1
    assert len(details) == 1
    assert len(details[0][1][0]) == module.DETAIL_WAVEFORM_BINS

    database.conn.execute("UPDATE files SET analysis_state='pending', analysis_version=0")
    database.conn.commit()
    pause.set()
    coordinator = module.AnalysisCoordinator(database.path, pause)
    coordinator.start()
    module.time.sleep(0.1)
    assert coordinator.isRunning()
    coordinator.cancel()
    assert coordinator.wait(3_000)
    states = {row[0] for row in database.conn.execute("SELECT analysis_state FROM files")}
    assert states == {"pending"}
    database.conn.close()
    application.processEvents()


def test_scanner_failure_always_finishes_and_persists_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_scan_failure", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.QApplication.instance() or module.QApplication([])

    root = tmp_path / "library"
    root.mkdir()
    database = module.AudioDatabase(str(tmp_path / "library.db"))

    def fail_scan_states(_self, roots, *, cancelled=None):
        assert roots == [str(root)]
        raise PermissionError("simulated database failure", str(root))

    monkeypatch.setattr(module.AudioDatabase, "scan_states", fail_scan_states)
    summaries = []
    scanner = module.Scanner([str(root)], database)
    scanner.done.connect(summaries.append)
    scanner.run()

    assert len(summaries) == 1
    assert summaries[0]["completed"] is False
    assert "Access denied" in summaries[0]["fatal_error"]
    assert "permissions" in summaries[0]["fatal_error"]
    session = database.conn.execute(
        "SELECT status,error FROM scan_sessions WHERE root=?", (module.normalize_path(root),)
    ).fetchone()
    assert session["status"] == "failed"
    assert session["error"] == summaries[0]["fatal_error"]
    assert str(root) not in session["error"] and "simulated database failure" not in session["error"]
    database.conn.close()


def test_main_window_resumes_interrupted_scan_on_startup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUNDEXPLORER_DATA_HOME", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOUNDEXPLORER_TRANSFER_HOME", str(tmp_path / "transfer"))
    monkeypatch.setenv("SOUNDEXPLORER_LEGACY_HOME", str(tmp_path / "legacy"))
    (tmp_path / "legacy").mkdir()
    source = Path(__file__).resolve().parents[1] / "soundexplorer.py"
    spec = importlib.util.spec_from_file_location("soundexplorer_resume_scan", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    application = module.QApplication.instance() or module.QApplication([])

    root = tmp_path / "library"
    root.mkdir()
    audio = root / "kick.wav"
    sf.write(audio, np.zeros(4_800, dtype=np.float32), 48_000, subtype="PCM_16")
    manager = module.DBManager(str(module.RUNTIME_PATHS.data))
    database = manager.open("Default DB")
    database.add_scan_root(str(root))
    database.begin_scan_sessions([str(root)], "interrupted-scan")
    database.conn.close()

    window = module.MainWindow()
    deadline = module.time.monotonic() + 10.0
    while module.time.monotonic() < deadline:
        application.processEvents()
        scanner = getattr(window, "_scanner", None)
        if scanner is not None and not scanner.isRunning() and not window._scan_active:
            break
        module.time.sleep(0.02)

    assert window.db.total_count() == 1
    session = window.db.conn.execute(
        "SELECT status FROM scan_sessions WHERE root=?", (module.normalize_path(root),)
    ).fetchone()
    assert session["status"] == "completed"
    assert window._scan_active is False
    window.close()
    application.processEvents()
