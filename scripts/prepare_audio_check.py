"""Prepare a disposable listening and DAW transfer library next to an isolated Windows build."""

import argparse
import hashlib
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_frozen import REQUIRED_FILES, runtime_files


def write_fixture(path, rate, channels, mask, seconds):
    """One 250 ms marker per second, moving to the next channel each second."""
    marker = np.sin(2 * np.pi * 512 * np.arange(rate // 4) / rate) * np.hanning(rate // 4) / 64
    block = np.zeros((rate, channels), np.float32)
    with sf.SoundFile(path, "x", rate, channels, format="WAVEX", subtype="PCM_24") as writer:
        for second in range(seconds):
            block.fill(0)
            block[rate // 4 : rate // 2, second % channels] = marker
            writer.write(block)

    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 3600 * rate)
    xml = b"<BWFXML><PROJECT>SoundExplorer QA</PROJECT></BWFXML>"
    with path.open("r+b") as stream:
        # These fixtures always have libsndfile's 40-byte extensible fmt header.
        offset = stream.read(128).index(b"fmt ") + 8
        stream.seek(offset + 20)
        stream.write(struct.pack("<I", mask))
        stream.seek(0, os.SEEK_END)
        for tag, body in [(b"bext", bext), (b"iXML", xml)]:
            stream.write(struct.pack("<4sI", tag, len(body)))
            stream.write(body)
            if len(body) % 2:
                stream.write(b"\0")
        size = stream.tell()
        stream.seek(4)
        stream.write(struct.pack("<I", size - 8))


def seed_library(root, include_long):
    media = root / "Fixtures"
    media.mkdir()
    for name, channels, mask in [
        ("01 左右 #LR.wav", 2, 0x3),
        ("02 后环绕 5.1.wav", 6, 0x3F),
        ("03 侧环绕 5.1.wav", 6, 0x60F),
        ("04 环绕 7.1.wav", 8, 0x63F),
    ]:
        write_fixture(media / name, 48000, channels, mask, 2 * channels)
    if include_long:
        write_fixture(media / "05 长选区 5.1.wav", 96000, 6, 0x60F, 300)

    for kind, leaf in (("DATA", "data-home"), ("LEGACY", "empty-legacy"), ("TRANSFER", "transfer")):
        os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(root / "beta-runtime" / leaf)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from soundexplorer_core.runtime import RuntimePaths
    from soundexplorer_core.storage import DBManager
    from soundexplorer_services.preferences import Preferences

    paths = RuntimePaths.discover()
    paths.ensure_writable_directories()
    if not Preferences(paths).save_config({"auto_play": False, "mcp_enabled": False, "mcp_background": False}):
        raise OSError("Could not disable auto-play and MCP in the test library.")
    manager = DBManager(paths.data)
    try:
        db = manager.open("Default DB")
        try:
            # Reuse the normal interrupted-scan recovery path on first launch.
            db.add_scan_root(str(media))
            db.begin_scan_sessions([str(media)], "audio-check")
        finally:
            db.conn.close()
    finally:
        manager.close_path_checks()
        manager._meta.close()
    return paths


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def components(directory):
    runtime = directory / "_internal"
    files = {item.relative_to(runtime).as_posix(): item for item in runtime_files(runtime)}
    if not REQUIRED_FILES.issubset(files):
        raise ValueError("The directory build is missing runtime files.")
    for name in ("SoundExplorer.exe", "SoundExplorer.MCP.exe", "integrations/reaper/SoundExplorer_Bridge.lua"):
        item = directory / name
        if not item.is_file() or item.resolve() != item.absolute():
            raise ValueError(f"Missing or linked component: {name}")
        yield item, "staging\\" + item.name
    for name, item in files.items():
        yield item, "staging\\_internal\\" + name.replace("/", "\\")


def prepare(build, include_long):
    launcher = build / "Start-SoundExplorer-Beta.cmd"
    executable = build / "dist" / "SoundExplorer.exe"
    manifest = build / "SHA256SUMS.txt"
    if not executable.is_file() or not (launcher.is_file() or manifest.is_file()):
        raise ValueError("Pass the output directory from build_release.ps1 -Isolated or -VerifyOnly.")
    records = []
    if manifest.is_file():
        records = manifest.read_text(encoding="ascii").splitlines()
        if digest(executable) + r"  staging\SoundExplorer.exe" not in records:
            raise ValueError("Executable does not match the verification manifest.")
        launcher = Path(__file__).with_name("Start-SoundExplorer-Beta.cmd")
    expected = {item: (digest(item), name) for item, name in components(executable.parent)}
    if records:
        staged = []
        for line in records:
            name = line.partition("  ")[2]
            if name.startswith("staging\\") and not name.startswith("staging\\licenses\\"):
                staged.append(line)
        if sorted(staged) != sorted(f"{value}  {name}" for value, name in expected.values()):
            raise ValueError("Runtime or integration does not match the verification manifest.")
    root = Path(tempfile.mkdtemp(prefix="audio-check-", dir=build))
    for component, (value, name) in expected.items():
        target = root / component.relative_to(build)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(component, target)
        if digest(target) != value:
            raise ValueError(f"Component changed while preparing the test library: {name}")
    seed_library(root, include_long)
    shutil.copyfile(launcher, root / launcher.name)
    return root


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--long", action="store_true", help="Include a 5-minute 96 kHz, six-channel WAV (~495 MiB).")
    args = parser.parse_args()
    print(prepare(args.build.resolve(), args.long))
