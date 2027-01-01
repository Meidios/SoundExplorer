"""Exercise post-publication errors separately from staging errors."""

import os
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_core import metadata
from soundexplorer_core.analysis import ANALYSIS_VERSION, PREVIEW_VERSION
from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata, write_metadata
from soundexplorer_core.storage import METADATA_VERSION, AudioDatabase
from soundexplorer_services.automation import Asset
from soundexplorer_services.file_tasks import MetadataTask
from soundexplorer_services.workers import Scanner


@pytest.fixture
def wave(tmp_path):
    path = tmp_path / "edit.wav"
    sf.write(path, np.arange(2000, dtype=np.int16), 48000)
    return path


@pytest.mark.parametrize("blocked", [False, True])
def test_failed_final_verification_recovers_or_keeps_backup(wave, monkeypatch, blocked):
    original = wave.read_bytes()
    replace = os.replace

    def read(path):
        if path == wave:
            raise metadata.MetadataError("verification failure")
        return read_audio_metadata(path)

    def publish(src, dst):
        if blocked and src.suffix == ".backup":
            raise PermissionError("restore blocked")
        replace(src, dst)

    monkeypatch.setattr(metadata, "read_audio_metadata", read)
    monkeypatch.setattr(os, "replace", publish)
    result = write_metadata(wave, MetadataPatch(title="New"))
    assert not result.success and "verification failure" in result.error_message
    backups = list(wave.parent.glob("*.backup"))
    if blocked:
        assert len(backups) == 1 and backups[0].read_bytes() == original
        assert result.error_code == "recovery_failed"
        assert "restore blocked" in result.error_message and str(backups[0]) in result.error_message
    else:
        assert wave.read_bytes() == original and not backups


def test_changed_source_during_staging_is_never_replaced(wave, monkeypatch):
    def read(path):
        tags = read_audio_metadata(path)
        if path != wave:
            wave.write_bytes(b"another edit")
        return tags

    monkeypatch.setattr(metadata, "read_audio_metadata", read)
    result = write_metadata(wave, MetadataPatch(title="New"))
    assert not result.success and wave.read_bytes() == b"another edit"
    assert list(wave.parent.glob("*.backup")) == []


def test_cleanup_error_does_not_undo_verified_edit(wave, monkeypatch):
    original = wave.read_bytes()
    unlink = Path.unlink

    def locked(path, **kwargs):
        if path.suffix == ".backup":
            raise PermissionError("cleanup blocked")
        unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    result = write_metadata(wave, MetadataPatch(title="Edited"))
    assert result.success and read_audio_metadata(wave).title == "Edited"
    backup, = wave.parent.glob("*.backup")
    assert str(backup) in result.warning and backup.read_bytes() == original


@pytest.mark.parametrize("state", ["ready", "running"])
def test_edit_preserves_ready_features_and_updates_source_identity(wave, state):
    db = AudioDatabase(str(wave.parent / "library.db"))
    try:
        path = str(wave)
        before = wave.stat()
        db.upsert(dict(
            path=path, name=wave.name, size=before.st_size, mtime_ns=before.st_mtime_ns,
            fmt="WAV", dur=2000 / 48000, rate=48000, ch=1, bits=16, analysis_state=state,
            analysis_version=ANALYSIS_VERSION, preview_version=PREVIEW_VERSION,
            metadata_version=METADATA_VERSION, integrated_lufs=-22, waveform="[[0.5,-0.5]]",
        ))
        task = MetadataTask([(path, db.path)], {"title": "Door slam"})
        task.run()
        assert task.written == 1 and not task.failures
        current = wave.stat()
        row = dict(db.get_by_path(path))
        assert current.st_size != before.st_size
        assert row["size"] == row["source_size"] == current.st_size
        assert row["mtime_ns"] == current.st_mtime_ns
        assert row["analysis_state"] == ("ready" if state == "ready" else "pending")
        assert row["integrated_lufs"] == -22 and row["waveform_data"] == "[[0.5,-0.5]]"
        fresh, = db.iter_search("slam", compact=True, features=True, automation=True)
        Asset("new", db.path, dict(fresh)).check()
        scanner = Scanner([path], db)
        summaries = []
        scanner.done.connect(summaries.append)
        scanner.run()
        result, = summaries
        assert result["skipped"] == 1 and result["updated"] == 0
    finally:
        db.conn.close()
