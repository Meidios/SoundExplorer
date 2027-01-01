"""Exercise a local verification build offscreen, then compare source-level WAV transfers."""

import argparse
import os
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scripts.check_region import check_region
from scripts.prepare_audio_check import digest, prepare
from soundexplorer_core.metadata import _read_chunk, read_wave_layout
from soundexplorer_core.regions import export_audio_region
from soundexplorer_core.safety import read_object

# Rate, channel count, duration in seconds and WAVE channel mask from audio-acceptance.md.
CASES = [(48000, 2, 4, 3), (48000, 6, 12, 63), (48000, 6, 12, 0x60F), (48000, 8, 16, 0x63F), (96000, 6, 300, 0x60F)]


def check_source(source, case):
    rate, channels, seconds, mask = case
    header = read_wave_layout(source)
    bext = _read_chunk(source, b"bext")
    xml = _read_chunk(source, b"iXML")
    if not header or struct.unpack_from("<I", header, 20)[0] != mask:
        raise ValueError(f"Unexpected channel mask in {source.name}")
    if (
        not bext
        or struct.unpack_from("<Q", bext, 338)[0] != rate * 3600
        or b"<PROJECT>SoundExplorer QA</PROJECT>" not in (xml or b"")
    ):
        raise ValueError(f"Unexpected BWF or iXML in {source.name}")
    with sf.SoundFile(source) as audio:
        if (audio.samplerate, audio.channels, audio.frames, audio.subtype) != (
            rate,
            channels,
            seconds * rate,
            "PCM_24",
        ):
            raise ValueError(f"Unexpected audio format in {source.name}")
        for second in range(seconds):
            block = audio.read(rate, dtype="int32", always_2d=True)
            channel = second % channels
            marker = block[rate // 4 : rate // 2, channel]
            if len(block) != rate or not np.any(marker) or np.count_nonzero(block) != np.count_nonzero(marker):
                raise ValueError(f"Unexpected marker in {source.name} at second {second}")


def check_snapshot(root, database, sources, *, first_scan=None):
    home = root / "beta-runtime" / "data-home"
    config = read_object(home / "config" / "soundexplorer_config.json")
    layout = read_object(home / "config" / "soundexplorer_layouts.json")
    if config.get("auto_play") is not False or not layout.get("autosave"):
        raise ValueError("Unexpected configuration or missing automatic layout")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Library integrity check failed")
        (session,) = db.execute("SELECT scan_id,status,discovered,processed,failed FROM scan_sessions")
        if session[1:] != ("completed", len(sources), len(sources), 0):
            raise ValueError("Fixture scan was not completed")
        rows = db.execute(
            "SELECT id,path,rate,channels,duration,analysis_state,is_missing,mtime_ns,last_seen_scan FROM files ORDER BY name"
        ).fetchall()
        for row, source in zip(rows, sources, strict=True):
            info = sf.info(source)
            # Only the first source changes in the interrupted rescan. Recovery
            # verifies unchanged rows in memory and preserves their original stamp.
            stamp = session[0] if first_scan is None or source == sources[0] else first_scan
            if row[1:] != (
                str(source),
                info.samplerate,
                info.channels,
                info.duration,
                "ready",
                0,
                source.stat().st_mtime_ns,
                stamp,
            ):
                raise ValueError(f"Unexpected index or analysis state for {source.name}")
        return session[0], [row[:2] for row in rows]


def check_workflow(root, command, *, include_long):
    sources = sorted((root / "Fixtures").glob("*.wav"))
    hashes = {}
    for source, case in zip(sources, CASES if include_long else CASES[:-1], strict=True):
        hashes[source] = digest(source)
        check_source(source, case)
    (database,) = (root / "beta-runtime" / "data-home" / "data").glob("lib_*.db")
    previous = None
    first_scan = None
    for phase in ("recovery", "interrupted rescan", "reopen"):
        if phase == "interrupted rescan":
            # Only the freshly generated kit is modified. Exercise exact UPDATE
            # and UPSERT identities on the same case-folded recovery request.
            stamp = sources[0].stat()
            os.utime(sources[0], ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
            with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
                db.execute("UPDATE scan_sessions SET status='running'")
                db.commit()
        started = time.perf_counter()
        subprocess.run(
            [*command, "--check-offscreen"],
            cwd=root,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
            check=True,
            timeout=90,
        )
        elapsed = time.perf_counter() - started
        session, rows = check_snapshot(root, database, sources, first_scan=first_scan)
        if first_scan is None:
            first_scan = session
        if previous is not None:
            old_session, old_rows = previous
            if rows != old_rows or (session == old_session) != (phase == "reopen"):
                raise ValueError(f"Unexpected scan session or changed file identities after {phase}")
        previous = session, rows
        print(f"PASS {phase}: {len(sources)} files, quick_check OK, process lifetime {elapsed:.3f} s", flush=True)

    # The app above runs the actual scan. Export here uses the working tree's core and a new destination.
    outputs = root / "beta-runtime" / "transfer" / "verification"
    outputs.mkdir()
    for source in sources:
        start = 17331
        end = sf.info(source).frames - 729
        output = outputs / f"{source.stem}_{start}-{end}.wav"
        export_audio_region(source, output, start, end)
        print(f"PASS {check_region(source, output, hashes[source])}", flush=True)
        print(f"  SHA256 source {hashes[source]} output {digest(output)}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="Fresh local build_release.ps1 -VerifyOnly output")
    parser.add_argument("--long", action="store_true", help="Include the five-minute 96 kHz fixture and transfer")
    args = parser.parse_args()
    build = args.build.resolve()
    manifest = (build / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
    root = prepare(build, args.long)
    exe = root / "dist" / "SoundExplorer.exe"
    if digest(exe) + r"  staging\SoundExplorer.exe" not in manifest:
        raise ValueError("The copied executable does not match this verification build")
    print(f"Test kit {root}", flush=True)
    check_workflow(root, [str(exe)], include_long=args.long)


if __name__ == "__main__":
    main()
