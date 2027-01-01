from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import numpy as np
import pytest
import soundfile as sf

from soundexplorer_services.file_tasks import RegionTransfer


def transfer(tmp_path, samples, *, file_source=True):
    path = tmp_path / f"source-{int(samples[1])}.wav"
    if file_source:
        sf.write(path, samples, 48000, subtype="PCM_16")
    return RegionTransfer(
        str(path) if file_source else "",
        "同名 #音效.wav",
        None if file_source else samples,
        48000,
        tmp_path / "transfer",
        8,
        40,
        frames=len(samples),
    )


@pytest.mark.parametrize("file_source", [True, False])
def test_concurrent_exports_never_overwrite_or_reencode(tmp_path, monkeypatch, file_source):
    samples = np.arange(128, dtype=np.int16)
    jobs = [transfer(tmp_path, audio, file_source=file_source) for audio in (samples, -samples)]
    folder = jobs[0].directory
    folder.mkdir()
    existing = folder / "同名 #音效_8-40.wav"
    existing.write_bytes(b"previous export")
    # Both writers must finish encoding before either one can take a name.
    barrier = Barrier(2, timeout=5)
    inspect = sf.info
    verified = []

    def simultaneous_verification(path):
        info = inspect(path)
        if Path(path).parent == folder:
            verified.append(path)
            barrier.wait()
        return info

    monkeypatch.setattr(sf, "info", simultaneous_verification)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(RegionTransfer.run, jobs))
    assert [job.error for job in jobs] == [None, None]
    assert {job.output.name for job in jobs} == {"同名 #音效_8-40_1.wav", "同名 #音效_8-40_2.wav"}
    assert len(verified) == 2
    for job, audio in zip(jobs, (samples, -samples), strict=True):
        assert np.array_equal(sf.read(job.output, dtype="int16")[0], audio[8:40])
    assert set(folder.iterdir()) == {existing, jobs[0].output, jobs[1].output}
    jobs[0].discard()
    jobs[0].discard()
    assert set(folder.iterdir()) == {existing, jobs[1].output}
    assert existing.read_bytes() == b"previous export"


@pytest.mark.parametrize("edit", ["replace", "rewrite", "move"])
def test_reject_drop_preserves_foreign_file(tmp_path, edit):
    job = transfer(tmp_path, np.arange(128, dtype=np.int16))
    job.run()
    assert not job.error and job.output
    output = job.output
    data = output.read_bytes()
    stamp = output.stat().st_mtime_ns
    other = tmp_path / "other.wav"
    if edit == "replace":
        # Same length and timestamp. Only the file ID distinguishes the new owner.
        other.write_bytes(data[::-1])
        os.utime(other, ns=(stamp, stamp))
        other.replace(output)
    elif edit == "rewrite":
        output.write_bytes(data[::-1])
        os.utime(output, ns=(stamp, stamp + 2_000_000_000))
    else:
        output.rename(other)
    job.discard()
    assert job.output is None
    if edit == "move":
        assert other.read_bytes() == data and not job.error
    else:
        assert output.read_bytes() == data[::-1]
        assert "changed" in job.error


def test_source_replaced_after_read_stops_delivery_then_retry_succeeds(tmp_path, monkeypatch):
    samples = np.arange(128, dtype=np.int16)
    job = transfer(tmp_path, samples)
    source = Path(job.source)
    replacement = tmp_path / "new.wav"
    sf.write(replacement, -samples, 48000, subtype="PCM_16")
    stamp = source.stat().st_mtime_ns
    os.utime(replacement, ns=(stamp, stamp))
    inspect = sf.info

    def replace_before_publish(path):
        info = inspect(path)
        if Path(path).parent == job.directory:
            replacement.replace(source)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(sf, "info", replace_before_publish)
        job.run()
    assert job.output is None and "Source changed" in job.error
    assert not list(job.directory.iterdir())
    retry = RegionTransfer(job.source, job.name, None, job.rate, job.directory, *job.bounds, frames=len(samples))
    retry.run()
    assert not retry.error and retry.output
    assert np.array_equal(sf.read(retry.output, dtype="int16")[0], -samples[8:40])


@pytest.mark.parametrize("file_source", [False, True])
@pytest.mark.parametrize("failure", ["denied", "collision", "cancel_after_publish"])
def test_interrupted_publish_preserves_other_exports_and_retries(tmp_path, monkeypatch, file_source, failure):
    from soundexplorer_services import transfer_files

    samples = np.arange(128, dtype=np.int16)
    job = transfer(tmp_path, samples, file_source=file_source)
    base = job.directory / "同名 #音效_8-40.wav"
    operation = "rename" if os.name == "nt" else "link"
    move = getattr(os, operation)
    attempts = []

    def race(temporary, target):
        attempts.append(target)
        if failure == "denied":
            raise PermissionError(13, "read-only transfer folder", str(target))
        if failure == "collision":
            base.write_bytes(b"other process")
            job.cancel()
            return move(temporary, target)
        move(temporary, target)
        job.cancel()

    with monkeypatch.context() as patch:
        patch.setattr(transfer_files.os, operation, race)
        job.run()
    assert attempts == [base] and job.output is None
    if failure == "denied":
        assert "permissions" in job.error and str(base) not in job.error and not job.cancelled
    else:
        assert job.cancelled and not job.error
    assert list(job.directory.iterdir()) == ([base] if failure == "collision" else [])
    retry = transfer(tmp_path, samples, file_source=file_source)
    retry.run()
    assert not retry.error
    if failure == "collision":
        assert base.read_bytes() == b"other process"
        assert retry.output.name == "同名 #音效_8-40_1.wav"
    else:
        assert retry.output == base
    assert np.array_equal(sf.read(retry.output, dtype="int16")[0], samples[8:40])


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and disposition")
def test_discard_cannot_be_redirected_between_validation_and_deletion(tmp_path, monkeypatch):
    from soundexplorer_services import transfer_files

    job = transfer(tmp_path, np.arange(128, dtype=np.int16))
    job.run()
    output = job.output
    other = tmp_path / "kept.wav"
    other.write_bytes(b"receiver")
    checked = []
    check = transfer_files._check_version

    def try_replacement(expected, actual):
        check(expected, actual)
        with pytest.raises(PermissionError):
            other.replace(output)
        checked.append(True)

    monkeypatch.setattr(transfer_files, "_check_version", try_replacement)
    job.discard()
    assert checked and not job.error and not output.exists()
    assert other.read_bytes() == b"receiver"
