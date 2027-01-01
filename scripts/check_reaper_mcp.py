"""Run the MCP acceptance matrix in a fresh portable copy of a trusted Windows REAPER installation."""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_region import check_region
from scripts.prepare_audio_check import digest, write_fixture

ROOT = Path(__file__).resolve().parents[1]
# Times in milliseconds, independent of the service's position calculations.
# (source rate, channel count, first signal, leading silence, length)
CLIPS = [
    (96000, 2, 200, 20, 280),
    (48000, 2, 300, 30, 320),
    (96000, 2, 400, 10, 340),
    (48000, 6, 250, 50, 6000),
    (48000, 8, 250, 50, 8000),
    (48000, 2, 100, 0, 8),
]


def seed(root, db):
    sources = []
    media = root / "fixtures"
    media.mkdir()
    for i, (rate, channels, signal, _, _) in enumerate(CLIPS):
        path = media / f"QA {i} 金属 %.wav"
        if channels == 2:
            data = np.zeros((rate, 2), dtype=np.float32)
            n = rate // 5 if i != 5 else 384
            tone = np.sin(2 * np.pi * (400 + 200 * i) * np.arange(n) / rate) * np.hanning(n) / 32
            start = signal * rate // 1000
            data[start : start + n, 0] = tone
            data[start : start + n, 1] = tone * 0.5
            sf.write(path, data, rate, subtype="PCM_24")
        else:
            write_fixture(path, rate, channels, 0x60F if channels == 6 else 0x63F, channels + 1)
        info = sf.info(path)
        st = path.stat()
        db.upsert(
            dict(
                path=str(path),
                name=path.name,
                fmt="WAV",
                size=st.st_size,
                rate=rate,
                ch=channels,
                bits=24,
                dur=info.duration,
                descr="test fixture",
                mtime_ns=st.st_mtime_ns,
            )
        )
        sources.append((path, digest(path)))
    return sources


def cases():
    # (case, base, interval, [(clip, track, expected snap position, extra arguments)])
    yield "single", "edit_cursor", None, [(0, 0, 12000, {})]
    yield "sequence", "time_selection", None, [(0, 0, 5000, {}), (1, 0, 5290, {}), (2, 0, 5590, {})]
    yield "sequence_interval", 3.0, 0.75, [(0, 0, 3000, {}), (1, 0, 3750, {}), (2, 0, 4500, {})]
    yield "custom", "edit_cursor", None, [(0, 1, 11920, dict(offset_ms=-80)), (2, 0, 12125, dict(offset_ms=125))]
    yield "takes", 2.5, None, [(i, 0, 2500, {}) for i in range(3)]
    yield "markers", "edit_cursor", None, [(0, 0, 9250, dict(marker_id=7)), (1, 0, 6500, dict(marker_id=42))]
    yield "custom_surround", 1.0, None, [(3, 2, 1000, {}), (4, 3, 1000, {})]
    yield "single_short", 4.0, None, [(5, 0, 4000, {})]


def clip_range(i, mode):
    rate, channels, signal, pre, length = CLIPS[i]
    if mode == "takes":
        pre, length = 30, 300
    return rate, channels, signal - pre, pre, length


def check_signal(file, path, i, mode):
    rate, channels, start, _, length = clip_range(i, mode)
    signal = np.fromfile(file, dtype="<f4").reshape(-1, channels)
    assert signal.shape == (length * 48, channels)
    expected, _ = sf.read(path, start=start * rate // 1000, frames=length * rate // 1000, dtype="float32")
    assert np.all(np.max(np.abs(expected), axis=0) > 0.01)
    step = rate // 48000
    # Narrow-band signals only. Compare the two rates on the same time grid, without shifting.
    error = float(np.abs(signal - expected[::step]).max())
    assert error <= (0 if step == 1 else 1e-6), (file, error)
    return error


def check_mix(root, batch, specs, mode, sources, active):
    path = root / f"{batch}.wav"
    signal, sr = sf.read(path, always_2d=True)
    assert sr == 48000 and sf.info(path).subtype == "PCM_24"
    channels = max(CLIPS[i][1] for i in active)
    length = max(target - clip_range(i, mode)[3] + clip_range(i, mode)[4] for i, _, target, _ in specs)
    assert signal.shape == (length * 48, channels)
    expected = np.zeros_like(signal)
    for i, track, target, _ in specs:
        if i not in active:
            continue
        rate, count, start, pre, duration = clip_range(i, mode)
        first = (target - pre) * 48
        data, _ = sf.read(sources[i][0], start=start * rate // 1000, frames=duration * rate // 1000, always_2d=True)
        # HeDa/gain uses 2^(dB/6). The other tracks feed the master at unity.
        gain = 0.5 if track == 0 and (root / "Effects/HeDa/gain").exists() else 1
        expected[first : first + duration * 48, :count] += gain * data[:: rate // 48000]
    error = float(np.abs(signal - expected).max())
    assert error <= 2**-22, (batch, error)
    return error


def verify(root, batch, sources, plan, result, specs, tracks):
    mode = plan["mode"]
    (root / f"{batch}.inspect").touch()
    lines = wait_for(root, f"{batch}.tsv").splitlines()
    assert (root / f"{batch}.rpp").is_file()
    rows = [line.split("\t") for line in lines]
    assert len(rows) == len(specs) == len(result["items"])
    assert len({r[0] for r in rows}) == (1 if mode == "takes" else len(specs))
    assert len({r[1] for r in rows}) == len(rows)
    if mode == "takes":
        assert [r[1] for r in rows] == [item["take_id"] for item in result["items"]]
    actual = {r[1]: r for r in rows}
    max_frames = max_audio_error = 0
    active = []
    for (i, track, target, _), item in zip(specs, result["items"], strict=True):
        row = actual[item["take_id"]]
        assert row[0] == item["item_id"] and row[2] == tracks[track] == item["track_id"]
        assert item["source_verified"]
        rate, _, start, pre, length = clip_range(i, mode)
        position, duration, snap, offset, speed, loop = map(float, row[3:9])
        assert speed == 1 and loop == 0
        path, sha = sources[i]
        delivered = Path(row[10])
        assert row[11] == delivered.name, row
        assert float(row[12]) == float(row[13]) == 0
        if plan["source_mode"] == "render":
            assert delivered.parent == root / "transfer"
            assert f"_{start * rate // 1000}-{(start + length) * rate // 1000}" in delivered.name
            check_region(path, delivered, sha)
            start = 0
        else:
            assert delivered == path and digest(path) == sha
        max_frames = max(
            max_frames,
            abs((position + snap) * 48000 - target * 48),
            abs(duration * 48000 - length * 48),
            abs(snap * 48000 - pre * 48),
            abs(offset * rate - start * rate / 1000),
        )
        if row[9] == "1":
            active.append(i)
            audio_id = row[0]
        else:
            assert mode == "takes"
            audio_id = row[1]
        error = check_signal(root / f"{batch}{audio_id}.f32", path, i, mode)
        max_audio_error = max(max_audio_error, error)
    assert active == ([0] if mode == "takes" else [spec[0] for spec in specs])
    assert max_frames < 0.000001, max_frames
    mix_error = check_mix(root, batch, specs, mode, sources, active)
    return dict(active=active, max_frame_error=max_frames, max_sample_error=max_audio_error, max_mix_error=mix_error)


async def exercise(root, server, sources):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {
        key: os.environ[key]
        for key in ("SOUNDEXPLORER_DATA_HOME", "SOUNDEXPLORER_TRANSFER_HOME", "SOUNDEXPLORER_LEGACY_HOME")
    }
    params = StdioServerParameters(
        command=str(server.resolve(strict=True)) if server else sys.executable,
        args=[] if server else ["-B", str(ROOT / "mcp_stdio.py")],
        env=env,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()

        async def call(tool, **args):
            reply = await client.call_tool(tool, args)
            assert not reply.isError, (tool, reply.content)
            return reply.structuredContent

        state = await call("get_reaper_context")
        assert state["project_name"] == "QA.rpp" and len(state["selected_items"]) == 1
        assert state["time_selection"] == [5, 8] and state["cursor"] == 12
        assert [t["channels"] for t in state["tracks"]] == [2, 2, 6, 8, 2]
        assert [t["selected"] for t in state["tracks"]] == [True, False, False, False, False]
        tracks = [t["track_id"] for t in state["tracks"]]
        assets = (await call("search_sounds", query="test fixture"))["results"]
        assert [a["name"] for a in assets] == [path.name for path, _ in sources]
        clips = {}
        for mode in ("normal", "takes"):
            specs = []
            for i, a in enumerate(assets[:3] if mode == "takes" else assets):
                rate, _, start, pre, length = clip_range(i, mode)
                specs.append(
                    dict(
                        asset_id=a["asset_id"],
                        start_frame=start * rate // 1000,
                        end_frame=(start + length) * rate // 1000,
                        anchor_frame=(start + pre) * rate // 1000,
                    )
                )
            clips[mode] = [c["clip_id"] for c in (await call("create_clips", clips=specs))["clips"]]

        project = state["project_id"]
        assert [m["position"] for m in state["markers"] if m["marker_id"] == 33] == [13, 14]
        for mode, items, reason in [
            ("markers", [dict(clip_id=clips["normal"][0], marker_id=11)], "non-region"),
            ("markers", [dict(clip_id=clips["normal"][0], marker_id=33)], "ambiguous"),
            ("takes", [dict(clip_id=c) for c in clips["normal"][:2]], "equal positions"),
            ("single", [dict(clip_id=clips["normal"][4])], "channel count"),
        ]:
            reply = await client.call_tool("prepare_reaper_transfer", dict(project_id=project, mode=mode, items=items))
            assert reply.isError and reason in reply.content[0].text, reply

        # Only move this run's disposable fixture directory. Never disconnect a real share.
        media = root / "fixtures"
        assert media.resolve().parent == root
        for delivery in ("reference", "render"):
            plan = await call(
                "prepare_reaper_transfer",
                project_id=project,
                mode="single",
                source_mode=delivery,
                items=[dict(clip_id=clips["normal"][0])],
            )
            offline = media.rename(root / "offline")
            try:
                reply = await client.call_tool("commit_reaper_transfer", dict(plan_id=plan["plan_id"]))
                assert reply.isError and "FileNotFoundError" in reply.content[0].text, reply
            finally:
                offline.rename(media)
            assert await call("get_reaper_context") == state
            assert not list((root / "transfer").glob("*.wav"))
            assert not list((root / "reaper-v1").glob("plan_*"))
        print("PASS preflight and local source outage", flush=True)

        index = 0
        for case, base, interval, specs in cases():
            mode = case.split("_")[0]
            ids = clips["takes" if mode == "takes" else "normal"]
            items = [
                dict(clip_id=ids[i], track_id=tracks[track] if mode == "custom" else None, **extra)
                for i, track, _, extra in specs
            ]
            for delivery in ("reference", "render"):
                index += 1
                batch = f"batch{index:02d}"
                print(batch, case, delivery, flush=True)
                before = set((root / "transfer").glob("*.wav"))
                plan = await call(
                    "prepare_reaper_transfer",
                    project_id=project,
                    mode=mode,
                    source_mode=delivery,
                    base_position=base,
                    interval_sec=interval,
                    items=items,
                )
                key = plan["plan_id"]
                result = await call("commit_reaper_transfer", plan_id=key)
                assert result["status"] == "success", result
                assert await call("commit_reaper_transfer", plan_id=key) == result
                assert await call("get_transfer_status", plan_id=key) == result
                assert len(set((root / "transfer").glob("*.wav")) - before) == (
                    len(items) if delivery == "render" else 0
                )
                metrics = verify(root, batch, sources, plan, result, specs, tracks)
                if delivery == "render":
                    reference, rate = sf.read(root / f"batch{index - 1:02d}.wav", dtype="int32")
                    rendered, other_rate = sf.read(root / f"{batch}.wav", dtype="int32")
                    assert rate == other_rate and np.array_equal(reference, rendered), case
                after = await call("get_reaper_context")
                assert {k for k in state if state[k] != after[k]} <= {"version"}, after
                report = dict(case=case, plan=plan, result=result, **metrics)
                (root / f"{batch}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print("PASS", metrics, flush=True)


def run(root, server):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox

    from soundexplorer import MainWindow
    from soundexplorer_core.runtime import RuntimePaths

    paths = RuntimePaths.discover()
    assert all(p.is_relative_to(root) for p in (paths.config, paths.data, paths.transfer, paths.legacy))
    app = QApplication([])
    window = MainWindow()
    window.show()
    sources = seed(root, window.db)
    window._settings.update(mcp_enabled=True, mcp_libraries=[window._lib_name], mcp_reaper=True, mcp_render=True)
    window._configure_automation()
    assert window.automation.server.isListening()

    def approve_test_batch():
        box = app.activeModalWidget()
        if isinstance(box, QMessageBox) and box.windowTitle() == "Send to REAPER" and box.text().startswith("QA.rpp "):
            box.button(QMessageBox.Ok).click()

    timer = QTimer(interval=30)
    timer.timeout.connect(approve_test_batch)
    timer.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(asyncio.run, asyncio.wait_for(exercise(root, server, sources), 120))
            while not job.done():
                app.processEvents()
                time.sleep(0.003)
            job.result()
    finally:
        timer.stop()
        window.close()
        end = time.monotonic() + 5
        while not window._closed and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.003)
        assert window._closed


def prepare_portable(root, reaper, gain=False):
    for kind, folder in (("DATA", root), ("TRANSFER", root / "transfer"), ("LEGACY", root / "empty")):
        os.environ[f"SOUNDEXPLORER_{kind}_HOME"] = str(folder)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    (root / "empty").mkdir()
    (root / "Plugins").mkdir()
    shutil.copyfile(reaper, root / "reaper.exe")
    # Keep the matching portable install revision so REAPER won't repopulate the empty VST scan path.
    shutil.copyfile(reaper.parent / "reaper-install-rev.txt", root / "reaper-install-rev.txt")
    for dll in ("reaper_wave.dll", "reaper_midi.dll", "jsfx.dll"):
        shutil.copyfile(reaper.parent / "Plugins" / dll, root / "Plugins" / dll)
    if gain:
        (root / "Effects/HeDa").mkdir(parents=True)
        shutil.copyfile(reaper.parent / "Effects/HeDa/gain", root / "Effects/HeDa/gain")
    (root / "reaper.ini").write_text(
        f"[REAPER]\nvstfullstate=49989\nvstpath64={root / 'empty'}\nvstpath={root / 'empty'}\n[audioconfig]\nmode=4\n",
        encoding="utf-8",
    )
    (root / "QA.rpp").write_text('<REAPER_PROJECT 0.1 "7.56/win64" 0\n SAMPLERATE 48000 1 0\n>\n', encoding="ascii")


def start_portable(root, *scripts):
    start = subprocess.STARTUPINFO()
    start.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    start.wShowWindow = subprocess.SW_HIDE
    return subprocess.Popen(
        [
            root / "reaper.exe",
            "-newinst",
            "-nosplash",
            "-ignoreerrors",
            "-cfgfile",
            root / "reaper.ini",
            root / "QA.rpp",
            *scripts,
        ],
        cwd=root,
        startupinfo=start,
        env=dict(os.environ, COMMONPROGRAMFILES=str(root / "empty"), LOCALAPPDATA=str(root)),
    )


def wait_for(root, name, timeout=10):
    end = time.monotonic() + timeout
    while not (root / name).is_file():
        if (root / "failed").exists():
            raise RuntimeError((root / "failed").read_text(encoding="utf-8"))
        if time.monotonic() > end:
            raise TimeoutError(name)
        time.sleep(0.03)
    return (root / name).read_text(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reaper", type=Path)
    parser.add_argument("--heda-gain", action="store_true", help="Include the installed Effects/HeDa/gain JSFX.")
    parser.add_argument("--server", type=Path, help="Optional trusted SoundExplorer.MCP.exe to use instead of source.")
    args = parser.parse_args()
    if sys.platform != "win32" or not __debug__:
        parser.error("Use Windows Python without -O.")
    root = Path(tempfile.mkdtemp(prefix="se-m7b-")).resolve()
    print("Evidence:", root, flush=True)
    from soundexplorer_services.reaper_install import BRIDGE, configure_startup

    prepare_portable(root, args.reaper.resolve(strict=True), args.heda_gain)
    shutil.copyfile(ROOT / "integrations/reaper" / BRIDGE, root / BRIDGE)
    configure_startup(root, root / BRIDGE)
    shutil.copyfile(Path(__file__).with_suffix(".lua"), root / "qa.lua")
    process = start_portable(root, root / "qa.lua")
    try:
        print("REAPER", wait_for(root, "ready", 55), flush=True)
        run(root, args.server)
    finally:
        (root / "done").touch()
        process.wait(timeout=15)
    assert process.returncode == 0


if __name__ == "__main__":
    main()
