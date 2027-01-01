import asyncio
import base64
import importlib.util
import io
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtWidgets import QApplication

from soundexplorer_core import __version__
from soundexplorer_core.analysis import ANALYSIS_VERSION
from soundexplorer_core.clips import RequestError
from soundexplorer_core.storage import AudioDatabase, CollectionsDB
from soundexplorer_mcp.schema import TOOLS
from soundexplorer_services import reaper_bridge as bridge
from soundexplorer_services.automation import Session

ROOT = Path(__file__).resolve().parents[1]


def seed(db, path, idx=0):
    rate = 96000
    data = np.zeros((2 * rate, 2), dtype=np.float32)
    tone = np.sin(2 * np.pi * (300 + idx * 100) * np.arange(rate // 4) / rate) * 0.1
    for start in (rate // 4, rate + rate // 4):
        data[start : start + len(tone), 0] = tone
    data[:, 1] = -data[:, 0]
    sf.write(path, data, rate, subtype="PCM_24")
    st = path.stat()
    db.upsert(
        dict(
            path=str(path),
            name=path.name,
            fmt="WAV",
            size=st.st_size,
            rate=rate,
            ch=2,
            bits=24,
            dur=2,
            descr="metal impact",
            cat="METAL",
            cateid="METLImpt",
            mtime_ns=st.st_mtime_ns,
            analysis_state="ready",
            analysis_version=ANALYSIS_VERSION,
            loudness_rms=-25,
            loudness_peak=-18,
            brightness=10 + idx,
            harmonicity=0.7,
            noisiness=0.1,
            crest_factor=7,
            spectral_rolloff=1200,
        )
    )


@pytest.fixture
def control(tmp_path):
    db = AudioDatabase(str(tmp_path / "demo.db"))
    for i in range(5):
        seed(db, tmp_path / f"金属 {i} %.wav", i)
    db.conn.close()
    session = Session()
    ctx = dict(libraries={"demo": db.path}, bridge=tmp_path / "bridge", folder=tmp_path / "transfer")

    def call(tool, **args):
        return session.run(tool, TOOLS[tool][0].model_validate(args), ctx)

    return call, session, ctx


def test_multi_library_sort_filters_and_read_only(control, tmp_path):
    call, session, ctx = control
    other = AudioDatabase(str(tmp_path / "other.db"))
    path = tmp_path / "AAA.wav"
    seed(other, path)
    ctx["libraries"]["other"] = other.path
    other.conn.close()
    shared = CollectionsDB(tmp_path)
    shared.create_collection("Group")
    key = shared.list_collections()[0][0]
    shared.add_to_collection(key, [str(path)])
    shared.set_favorite(str(path), True)
    shared.conn.close()
    ctx["shared"] = tmp_path / "collections.db"
    assert call("search_sounds", limit=1)["results"][0]["name"] == "AAA.wav"
    assert len(call("search_sounds", libraries=["demo"])["results"]) == 5
    matches = call("search_sounds", collection_id=key, favorites_only=True)["results"]
    assert [m["name"] for m in matches] == ["AAA.wav"]
    assert not call("search_sounds", exclude=["impact"])["results"]
    session.cancel.set()
    with pytest.raises(InterruptedError):
        call("search_sounds")


def test_approved_library_and_event_workflow(control):
    call, session, ctx = control
    page = call("search_sounds", query="metal impact", channels=[2], cat_id="METLImpt", limit=2)
    assert len(page["results"]) == 2 and page["has_more"]
    assert not call("search_sounds", duration_max_sec=0.4)["results"]
    asset = page["results"][0]["asset_id"]
    assert call("search_sounds", offset=2, limit=1)["results"][0]["name"] != page["results"][0]["name"]
    assert len(call("find_similar", asset_id=asset)["results"]) == 4
    segments = call(
        "find_similar_segments", reference_asset_id=asset, start_frame=0, end_frame=96_000, limit=4
    )
    assert segments["results"]
    segment = segments["results"][0]
    selected_assets, selected_clips = call("select_segment", segment_id=segment["segment_id"])
    assert selected_assets[0].id == segment["asset_id"]
    assert (selected_clips[0].start_frame, selected_clips[0].end_frame) == (
        segment["start_frame"], segment["end_frame"]
    )
    assert "path" not in call("inspect_sounds", asset_ids=[asset])["results"][0]
    for mode in ("transient", "silence"):
        result = call("analyze_regions", asset_id=asset, mode=mode, max_duration_ms=400)
        assert len(result["regions"]) == 2
    for mode in ("continuous", "loop_candidate"):
        assert call("analyze_regions", asset_id=asset, mode=mode, window_sec=0.1)["regions"]
    reg = result["regions"][1]
    assert reg["crest_factor_db"] == pytest.approx(3.01, abs=0.05)
    clip = call(
        "create_clips", clips=[dict(asset_id=asset, region_id=reg["region_id"], pre_roll_ms=20, snap_to="onset")]
    )["clips"][0]
    assert clip["anchor_frame"] == reg["onset_frame"]
    key = clip["clip_id"]
    assert call("update_clip", clip_id=key, revision=1, end_sec=1.7)["revision"] == 2
    with pytest.raises(RequestError):
        call("update_clip", clip_id=key, revision=1, end_sec=1.9)
    sample = call("preview_audio", clip_id=key)
    assert sf.info(io.BytesIO(base64.b64decode(sample["audio"]))).channels == 2
    with pytest.raises(KeyError):
        Session().run("inspect_sounds", TOOLS["inspect_sounds"][0](asset_ids=[asset]), ctx)
    path = session.asset(asset).path
    with open(path, "ab") as f:
        f.write(b"\0")
    with pytest.raises(RequestError, match="changed"):
        call("select_clip", clip_id=key)


@pytest.fixture
def daw(control, tmp_path, monkeypatch):
    from lupa.lua54 import LuaRuntime

    call, session, ctx = control
    root = tmp_path / "reaper-v1"
    root.mkdir()
    ctx.update(bridge=root, confirmed=True)
    lua = LuaRuntime()
    r = lua.globals()
    r.test_root = str(tmp_path)
    r.exists = lambda file: Path(file).exists()

    def list_file(index):
        files = sorted(root.glob("*.req"))
        return files[index].name if index < len(files) else None

    r.list_file = list_file
    lua.execute((ROOT / "tests/reaper_mock.lua").read_text(encoding="utf-8"))
    lua.execute((ROOT / "integrations/reaper/SoundExplorer_Bridge.lua").read_text(encoding="utf-8"))

    def wait(_):
        r.tick()
        return False

    monkeypatch.setattr(session.cancel, "wait", wait)
    state = call("get_reaper_context")
    assert state["project_name"] == "Metal Test.rpp"
    assert state["tracks"][1]["name"] == "金属 1"
    clips = []
    for result in call("search_sounds", query="metal impact")["results"]:
        asset = result["asset_id"]
        event = call("analyze_regions", asset_id=asset)["regions"][0]
        clips.append(dict(asset_id=asset, region_id=event["region_id"], snap_to="onset", pre_roll_ms=20))
    items = [dict(clip_id=c["clip_id"]) for c in call("create_clips", clips=clips)["clips"]]
    return call, r, items


@pytest.mark.skipif(sys.platform != "win32", reason="Windows code page 1252")
def test_reaper_context_preserves_utf8_tracks_in_western_locale(daw):
    call, runtime, _ = daw
    previous = runtime.os.setlocale(None, "ctype")
    try:
        assert runtime.os.setlocale("English_United States.1252", "ctype")
        state = call("get_reaper_context")
        assert state["tracks"][1]["name"] == "金属 1"
    finally:
        runtime.os.setlocale(previous, "ctype")


def test_native_placement_reuses_verified_bridge(daw, control):
    from soundexplorer_core.studio import recording
    from soundexplorer_mcp.schema import Plan
    from soundexplorer_services import reaper_bridge
    from soundexplorer_ui.delivery import prepare_placement

    call, r, items = daw
    _, session, ctx = control
    source = session.asset(session.clips[items[0]["clip_id"]].asset_id).path
    take = dict(recording(source), start=123, anchor=246)
    params = dict(mode="single", source_mode="reference", items=[dict(track_id="track0")])
    state = call("get_reaper_context")
    plan = prepare_placement(session, [take], state, params, ctx)
    assert r.added == 0
    result = reaper_bridge.transfer(session, "commit_reaper_transfer", Plan(plan_id=plan["plan_id"]), ctx)
    assert result["status"] == "success" and r.added == 1
    assert result["items"][0]["snap_offset"] == pytest.approx(123 / take["rate"])


def test_rendered_loop_batch_uses_actual_period_and_unity_reaper_takes(daw, control):
    from soundexplorer_core.loops import Loop
    from soundexplorer_core.source_identity import SourceIdentity
    from soundexplorer_core.studio import recording
    from soundexplorer_mcp.schema import Plan
    from soundexplorer_ui.delivery import prepare_placement

    call, r, items = daw
    _, session, ctx = control
    source = session.asset(session.clips[items[0]["clip_id"]].asset_id).path
    take = dict(recording(source), speed=1.37, reverse=True, gain=-6)
    version = SourceIdentity.from_stat(os.stat(source))
    batch = []
    for n, start in enumerate((21003, 112002), 1):
        loop = Loop(start, start + 35354, 961, "S-curve")
        clip = loop.clip(dict(take, label=f"Metal_{n:02}", anchor=start + 2300), (0, take["frames"]), version)
        batch.append(clip)
    rows = [dict(track_id="track0", speed=t["speed"], reverse=t["reverse"], gain_db=t["gain"]) for t in batch]
    params = dict(mode="sequence", source_mode="render", items=rows)
    state = call("get_reaper_context")
    plan = prepare_placement(session, batch, state, params, ctx)
    a, b = plan["items"]
    period = round((35354 - 961) / take["speed"])
    assert a["length"] == b["length"] == period / take["rate"]
    assert b["position"] == pytest.approx(a["position"] + a["length"])
    assert a["snap_offset"] == round((35354 - 1 - 2300) / take["speed"]) / take["rate"]
    r.reaper.GetMediaSourceLength = lambda path: sf.info(path).duration
    result = bridge.transfer(session, "commit_reaper_transfer", Plan(plan_id=plan["plan_id"]), ctx)
    assert result["status"] == "success" and r.added == 2 and r.begun == r.ended == 1
    assert (r.last_take.D_PLAYRATE, r.last_take.D_VOL, r.last_take.B_REVERSE) == (1, 1, None)
    assert r.last_take.P_NAME == "Metal_02.wav"
    assert all(sf.info(ctx["folder"] / f"Metal_{n:02}.wav").frames == period for n in (1, 2))


def test_create_stems_append_once_and_verify_tracks(daw, control):
    from soundexplorer_core.studio import recording
    from soundexplorer_mcp.schema import Plan
    from soundexplorer_services import reaper_bridge

    call, r, items = daw
    _, session, ctx = control
    source = session.asset(session.clips[items[0]["clip_id"]].asset_id).path
    r.track_count = 2
    state = call("get_reaper_context")
    batch = [dict(recording(source), column=column, lane=i) for column in range(2) for i in range(7)]
    plan = reaper_bridge.prepare_stems(session, batch, state)
    assert plan["new_tracks"] == 5 and r.added == 0 and r.track_count == 2
    key = Plan(plan_id=plan["plan_id"])
    result = reaper_bridge.transfer(session, "commit_reaper_transfer", key, ctx)
    assert result["status"] == "success", result
    assert r.track_count == 7 and r.added == 14 and r.begun == r.ended == 1
    assert [item["track_id"] for item in result["items"]] == [f"track{i}" for i in range(7)] * 2
    assert [item["position"] for item in result["items"]] == [12] * 7 + [14] * 7
    assert reaper_bridge.transfer(session, "commit_reaper_transfer", key, ctx) == result
    assert r.added == 14


def test_five_layer_lua_bridge(daw):
    call, r, items = daw
    layers = call(
        "prepare_reaper_layers",
        project_id="project-1",
        source_mode="reference",
        boundary="preview",
        items=[
            dict(clip_id=items[0]["clip_id"], track_id="track0", column=0),
            dict(clip_id=items[1]["clip_id"], track_id="track1", column=0),
        ],
    )
    assert layers["operation"] == "layers" and layers["columns"]
    loop = call(
        "prepare_reaper_loop",
        project_id="project-1",
        source_mode="reference",
        items=[dict(clip_id=items[0]["clip_id"], track_id="track0")],
    )
    assert loop["operation"] == "loop" and loop["mode"] == "loop"
    plan = call("prepare_reaper_transfer", project_id="project-1", mode="stack", items=items)
    assert r.added == 0
    result = call("commit_reaper_transfer", plan_id=plan["plan_id"])
    assert result["status"] == "success", result
    assert call("commit_reaper_transfer", plan_id=plan["plan_id"]) == result
    assert call("get_transfer_status", plan_id=plan["plan_id"]) == result
    assert r.added == 5 and r.begun == r.ended == 1
    for i, item in enumerate(result["items"]):
        assert item["track_id"] == f"track{i}"
        assert item["position"] + item["snap_offset"] == pytest.approx(12)
        assert item["source_offset"] == pytest.approx(0.23)


def test_mcp_replacement_preflight_and_commit(daw):
    call, r, items = daw
    api = r.reaper
    item = api.AddMediaItemToTrack(0)
    take = api.AddTakeToMediaItem(item)
    item["D_POSITION"] = 12
    item["D_LENGTH"] = 1
    item["D_SNAPOFFSET"] = 0
    item["D_FADEINLEN"] = 0.01
    item["D_FADEOUTLEN"] = 0.02
    api.CountSelectedMediaItems = lambda _project: 1
    api.GetSelectedMediaItem = lambda _project, _index: item
    api.GetActiveTake = lambda _item: take

    state = call("get_reaper_context")
    assert state["selected_items"][0]["item_id"] == item["id"]
    plan = call(
        "prepare_reaper_replace",
        project_id=state["project_id"],
        source_mode="reference",
        items=[dict(item_id=item["id"], take_id=take["id"], clip_id=items[0]["clip_id"], boundary="preserve")],
    )
    assert plan["operation"] == "replace" and plan["items"][0]["item_id"] == item["id"]
    result = call("commit_reaper_transfer", plan_id=plan["plan_id"])
    assert result["status"] == "success" and result["items"][0]["item_id"] == item["id"]


@pytest.mark.parametrize("mode", ["single", "sequence", "markers", "custom", "takes"])
def test_placements_and_render(daw, control, mode, tmp_path):
    call, r, items = daw
    choices = items[: 1 if mode == "single" else 2]
    for i, entry in enumerate(choices):
        entry["track_id"] = "track0"
        if mode == "markers":
            entry["marker_id"] = 42
        if mode == "custom":
            entry["offset_ms"] = i * 50
    plan = call(
        "prepare_reaper_transfer",
        project_id="project-1",
        mode=mode,
        items=choices,
        source_mode="render",
        interval_sec=1.5 if mode == "sequence" else None,
    )
    result = call("commit_reaper_transfer", plan_id=plan["plan_id"])
    assert result["status"] == "success"
    assert r.added == (1 if mode in ("single", "takes") else 2)
    assert len(list((tmp_path / "transfer").glob("*.wav"))) == len(choices)
    last = result["items"][-1]
    assert last["source_offset"] == 0
    assert last["position"] + last["snap_offset"] == pytest.approx(
        dict(sequence=13.5, markers=20, custom=12.05).get(mode, 12)
    )
    rendered = Path(r.last_take.source)
    assert r.last_take.P_NAME == rendered.name
    _, session, _ = control
    clip = session.clips[choices[-1]["clip_id"]]
    source = Path(session.asset(clip.asset_id).path)
    assert rendered.name == f"{source.stem}_{clip.start_frame}-{clip.end_frame}.wav"
    assert sf.info(rendered).subtype == sf.info(source).subtype
    np.testing.assert_array_equal(sf.read(rendered, dtype="int32")[0],
                                  sf.read(source, start=clip.start_frame, stop=clip.end_frame, dtype="int32")[0])
    assert r.last_item.D_FADEINLEN == r.last_item.D_FADEOUTLEN == 0


def test_ambiguous_marker_is_not_silently_retargeted(daw):
    call, r, items = daw
    item = dict(items[0], track_id="track0", marker_id=33)
    with pytest.raises(RequestError, match="ambiguous"):
        call("prepare_reaper_transfer", project_id="project-1", mode="markers", items=[item])
    assert r.added == 0


@pytest.mark.parametrize("rate", [48000, 96000])
def test_reference_offset_rounding_only_when_resampling(daw, rate):
    call, r, items = daw
    r.project_rate = rate
    plan = call(
        "prepare_reaper_transfer", project_id="project-1", mode="single", items=[dict(items[0], track_id="track0")]
    )
    result = call("commit_reaper_transfer", plan_id=plan["plan_id"])
    assert result["status"] == "success"
    offset = plan["items"][0]["source_offset"]
    if rate == 96000:
        assert r.last_take.D_STARTOFFS == offset
    else:
        assert 0 < (r.last_take.D_STARTOFFS - offset) * 96000 < 1e-6


def test_changed_project_clip_and_partial(daw):
    call, r, items = daw

    def plan():
        return call("prepare_reaper_transfer", project_id="project-1", mode="stack", items=items)["plan_id"]

    key = plan()
    r.version += 1
    with pytest.raises(RequestError, match="Project changed"):
        call("commit_reaper_transfer", plan_id=key)
    key = plan()
    call("update_clip", clip_id=items[0]["clip_id"], revision=1, end_sec=0.7)
    with pytest.raises(RequestError, match="Clip edited"):
        call("commit_reaper_transfer", plan_id=key)
    assert r.added == 0
    r.fail_at = 3
    result = call("commit_reaper_transfer", plan_id=plan())
    assert result["status"] == "partial" and len(result["items"]) == 2
    assert r.begun == r.ended == 1


def test_unapproved_or_ambiguous_write_rejected(daw, control):
    call, r, items = daw
    _, _, ctx = control
    with pytest.raises(RequestError):
        call("prepare_reaper_transfer", project_id="project-1", mode="single", items=items[:1])
    with pytest.raises(RequestError):
        call("prepare_reaper_transfer", project_id="other", mode="stack", items=items)
    ctx["confirmed"] = False
    plan = call("prepare_reaper_transfer", project_id="project-1", mode="stack", items=items)
    with pytest.raises(RequestError, match="Approval"):
        call("commit_reaper_transfer", plan_id=plan["plan_id"])
    assert r.added == 0


def test_unknown_receipt_never_resubmits(daw, monkeypatch):
    call, r, items = daw
    key = call("prepare_reaper_transfer", project_id="project-1", mode="stack", items=items)["plan_id"]
    request = bridge.request
    attempts = []

    def drop(session, root, key, rows, timeout=6):
        if rows[0][0] == "commit":
            attempts.append(key)
            return None
        return request(session, root, key, rows, timeout)

    monkeypatch.setattr(bridge, "request", drop)
    for _ in range(2):
        assert call("commit_reaper_transfer", plan_id=key)["status"] == "unknown"
    assert attempts == [key]


@asynccontextmanager
async def connection():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {
        k: os.environ[k]
        for k in ("SOUNDEXPLORER_DATA_HOME", "SOUNDEXPLORER_LEGACY_HOME", "SOUNDEXPLORER_TRANSFER_HOME")
    }
    frozen = os.getenv("SE_TEST_MCP_EXE")
    server = StdioServerParameters(
        command=frozen or sys.executable, args=[] if frozen else ["-B", str(ROOT / "mcp_stdio.py")], env=env
    )
    async with stdio_client(server) as (r, w), ClientSession(r, w) as client:
        initialized = await client.initialize()
        assert initialized.serverInfo.version == __version__
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == set(TOOLS)
        assert tools["get_library_permissions"].annotations.readOnlyHint
        for name in ("select_results", "open_collection", "create_collection", "add_to_collection"):
            assert not tools[name].annotations.readOnlyHint

        async def run(tool, **arguments):
            reply = await client.call_tool(tool, arguments)
            assert not reply.isError, reply.content
            return reply.structuredContent

        yield client, run


async def _client(audio_allowed, simulated_device=False):
    async with connection() as (client, run):
        assert (await run("list_libraries"))["libraries"] == ["Default DB"]
        assert not (await run("get_library_permissions"))["permissions"]["collections"]
        assert (await client.call_tool("create_collection", {"name": "denied"})).isError
        assert (await client.call_tool("search_sounds", {"libraries": ["forbidden"]})).isError
        assert (await client.call_tool("get_reaper_context", {})).isError
        page = await run("search_sounds", query="metal impact")
        a = page["results"][0]["asset_id"]
        assert (await client.call_tool("add_to_collection", {"collection_id": 1, "asset_ids": [a]})).isError
        r = await run("analyze_regions", asset_id=a)
        assert len(r["regions"]) == 2
        c = (
            await run("create_clips", clips=[dict(asset_id=a, start_frame=22080, end_frame=48000, anchor_frame=24000)])
        )["clips"][0]
        preview = await client.call_tool("preview_audio", dict(clip_id=c["clip_id"]))
        assert preview.isError != audio_allowed
        if audio_allowed:
            assert len(base64.b64decode(preview.content[0].data)) > 65536
            assert preview.structuredContent["frames"] == 25920
        await run("show_results", clip_ids=[c["clip_id"]], reasons=["First attack"])
        await run("select_clip", clip_id=c["clip_id"])
        result = await run("get_context")
        assert result["selection"] == [22080, 48000]
        assert result["asset"]["name"] == "金属.wav"
        assert result["clip"]["clip_id"] == c["clip_id"]
        adjusted = await run("update_clip", clip_id=c["clip_id"], revision=1, start_frame=20000)
        assert adjusted["selection_updated"]
        assert (await run("get_context"))["selection"] == [20000, 48000]
        if simulated_device:
            for action in ("play", "loop"):
                played = await run("audition", action=action, clip_id=c["clip_id"])
                assert played["playing"] and played["selection"] == [20000, 48000]
                assert not (await run("audition", action="stop"))["playing"]
        await run("audition", action="stop")


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mcp_app", ROOT / "soundexplorer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(module, "_resolve_audio_device", lambda cfg: (None, ""))
    monkeypatch.setattr(module.MainWindow, "_resume_interrupted_work", lambda self: None)
    w = module.MainWindow()
    w.show()
    try:
        assert w.automation is None
        seed(w.db, tmp_path / "金属.wav")
        w._settings.update(mcp_enabled=True, mcp_libraries=[w._lib_name])
        monkeypatch.setattr(w.player, "_ensure_stream", lambda: True)
        w.player._output_sr = 48000
        w.player._output_ch = 2
        yield w
    finally:
        w.close()
        end = time.monotonic() + 4
        while not w._closed and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)


def run_client(w, workflow):
    w._configure_automation()
    assert w.automation.server.isListening()
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(asyncio.run, asyncio.wait_for(workflow, timeout=35))
        end = time.monotonic() + 45
        while not job.done() and time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.003)
        if not job.done():
            w._settings["mcp_enabled"] = False
            w._configure_automation()
        return job.result(timeout=5)


@pytest.mark.parametrize("audio_allowed", [False, True])
def test_real_stdio_and_gui(desktop, audio_allowed):
    w = desktop
    w._settings["mcp_audio"] = audio_allowed
    run_client(w, _client(audio_allowed, simulated_device=True))
    assert w.wav.timeline.selection == (20000, 48000)
    assert w.wav.candidates == [(20000, 48000)]
    assert w.player.loop and not w.player.playing
    assert "Auditioned" in w._active_tab.candidates[0][0]["candidate_status"]
    assert len(w._tabs) == 2
    w.tabBar.setCurrentIndex(0)
    w.tabBar.setCurrentIndex(1)
    assert len(w.tbl.model().rows) == 1
    assert not w.coldb.list_collections()
    w._settings["mcp_enabled"] = False
    w._configure_automation()
    assert not w.automation.server.isListening()


async def collection_workflow(mixed_id):
    async with connection() as (client, run):
        access = await run("get_library_permissions")
        assert access["enabled"] and access["permissions"]["collections"]
        assert access["libraries"] == [
            {"name": "Default DB", "authorized": True},
            {"name": "Other", "authorized": True},
            {"name": "Private", "authorized": False},
        ]
        assert (await run("list_libraries"))["libraries"] == ["Default DB", "Other"]
        assert (await client.call_tool("search_sounds", {"libraries": ["Private"]})).isError
        assert (await run("open_collection", collection_id=mixed_id))["files"] == 1
        assert (await run("get_context"))["collection_id"] == mixed_id
        assert (await client.call_tool("open_collection", {"name": "missing"})).isError
        assert (await client.call_tool("create_collection", {"name": "  "})).isError
        new = await run("create_collection", name="  金属撞击  ")
        cid = new["collection_id"]
        assert new == {"collection_id": cid, "name": "金属撞击", "created": True}
        assert await run("create_collection", name=new["name"]) == dict(new, created=False)
        assert (await run("open_collection", name=new["name"]))["files"] == 0
        assert (await client.call_tool("add_to_collection", {"collection_id": cid, "use_selection": True})).isError

        page = await run("search_sounds", query="metal")
        ids = [row["asset_id"] for row in page["results"]]
        assert [r["name"] for r in page["results"]] == ["A.wav", "B.wav", "金属.wav"]
        assert (await run("select_results", search_id=page["search_id"]))["selected"] == 3
        selected = await run("select_results", asset_ids=[ids[2], ids[0], ids[2]])
        assert selected == {"selected": 2, "asset_ids": [ids[2], ids[0]]}
        assert (await client.call_tool("select_results", {"asset_ids": [ids[1], "expired"]})).isError
        context = await run("get_context")
        assert context["selected_count"] == 2
        assert [r["name"] for r in context["selected_assets"]] == ["A.wav", "金属.wav"]
        assert [r["asset_id"] for r in context["selected_assets"]] == [ids[0], ids[2]]
        assert (await run("get_context"))["selected_assets"] == context["selected_assets"]
        assert (
            await client.call_tool("add_to_collection", {"collection_id": cid, "asset_ids": [ids[0], "bad"]})
        ).isError
        assert not (await run("search_sounds", collection_id=cid))["results"]
        added = await run("add_to_collection", collection_id=cid, use_selection=True)
        assert (added["added"], added["already_present"]) == (2, 0)
        repeated = await run("add_to_collection", name=new["name"], asset_ids=selected["asset_ids"])
        assert (repeated["added"], repeated["already_present"]) == (0, 2)
        assert (await run("open_collection", collection_id=cid))["files"] == 2
        updated = await run("add_to_collection", collection_id=cid, search_id=page["search_id"])
        assert (updated["added"], updated["already_present"]) == (1, 2)
        assert len((await run("search_sounds", collection_id=cid))["results"]) == 3
        return cid


def test_collection_workflow_over_stdio(desktop, tmp_path):
    w = desktop
    other = w.dbmgr.create("Other")
    seed(other, tmp_path / "A.wav")
    seed(other, tmp_path / "B.wav")
    other.conn.close()
    private = w.dbmgr.create("Private")
    seed(private, tmp_path / "secret.wav")
    private.conn.close()
    mixed_id, _ = w.coldb.create_collection("Mixed")
    w.coldb.add_to_collection(mixed_id, [tmp_path / "金属.wav", tmp_path / "secret.wav"])
    w._settings.update(mcp_libraries=["Default DB", "Other"], mcp_collections=True)
    cid = run_client(w, collection_workflow(mixed_id))
    assert w._collection_filter == cid and w._active_tab.candidates is None
    assert len(w.tbl.model().rows) == w.coldb.get_collection_count(cid) == 3
    assert w.colList.currentItem().text().strip() == "金属撞击  (3)"
    assert not w.player.playing
    assert len(w._tabs) == 5
    w.tabBar.setCurrentIndex(3)
    assert w.tbl.get_selected_paths() == [str(tmp_path / "A.wav"), str(tmp_path / "金属.wav")]
    w._settings.update(mcp_workspace=False)
    for tool in ("open_collection", "select_results"):
        with pytest.raises(RequestError, match="Workspace"):
            w.automation.snapshot(tool)
    w._settings.update(mcp_workspace=True, mcp_libraries=["Default DB"])
    with pytest.raises(RequestError, match="authorized"):
        w.automation.snapshot("add_to_collection", use_selection=True)
    assert w.automation.snapshot("get_context")["selected"] == []
    w._settings.update(mcp_libraries=[])
    for tool in ("open_collection", "create_collection", "add_to_collection"):
        with pytest.raises(RequestError, match="Authorize"):
            w.automation.snapshot(tool)


def test_collection_request_limits_and_source_changes(control):
    call, session, ctx = control
    select = TOOLS["select_results"][0]
    add = TOOLS["add_to_collection"][0]
    for params in ({}, {"asset_ids": []}, {"search_id": "x", "asset_ids": ["y"]}, {"asset_ids": ["x"] * 101}):
        with pytest.raises(ValueError):
            select(**params)
    for params in ({"name": "a", "collection_id": 1}, {"collection_id": 0}, {}, {"name": "a", "search_id": "x"}):
        with pytest.raises(ValueError):
            add(**params, use_selection=True)
    page = call("search_sounds", limit=2)
    ids = [r["asset_id"] for r in page["results"]]
    with pytest.raises(RequestError, match="No files"):
        call("select_results", search_id=call("search_sounds", query="unmatched")["search_id"])
    with open(session.asset(ids[0]).path, "ab") as f:
        f.write(b"changed")
    with pytest.raises(RequestError, match="stale"):
        call("add_to_collection", collection_id=1, asset_ids=ids)
    with closing(sqlite3.connect(ctx["libraries"]["demo"])) as conn:
        conn.execute("UPDATE files SET is_missing=1 WHERE path=?", (session.asset(ids[1]).path,))
        conn.commit()
    with pytest.raises(RequestError, match="unavailable"):
        call("select_results", asset_ids=[ids[1]])


def test_selection_change_before_collection_write(desktop, tmp_path, monkeypatch):
    from soundexplorer_ui.automation_session import Client
    from soundexplorer_ui.results import TableSelection

    w = desktop
    w._settings["mcp_collections"] = True
    seed(w.db, tmp_path / "second.wav")
    cid, _ = w.coldb.create_collection("Review")
    original = Client.add_to_collection

    def change_selection(client, assets):
        w.tbl.restore_selection(TableSelection((assets[0].path,)))
        original(client, assets)

    monkeypatch.setattr(Client, "add_to_collection", change_selection)

    async def workflow():
        async with connection() as (client, run):
            page = await run("search_sounds")
            assert (await run("select_results", search_id=page["search_id"]))["selected"] == 2
            result = await client.call_tool("add_to_collection", {"collection_id": cid, "use_selection": True})
            assert result.isError and "Selection changed" in result.content[0].text
            assert (await run("get_context"))["selected_count"] == 1

    run_client(w, workflow())
    assert w.coldb.get_collection_count(cid) == 0


def test_collection_write_rolls_back_whole_batch(tmp_path):
    db = CollectionsDB(tmp_path)
    try:
        cid, _ = db.create_collection("batch")
        db.conn.execute(
            "CREATE TRIGGER reject_second BEFORE INSERT ON collection_items WHEN NEW.file_path='bad.wav' "
            "BEGIN SELECT RAISE(ABORT, 'write failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.add_to_collection(cid, ["ok.wav", "bad.wav"])
        assert db.get_collection_count(cid) == 0
        assert db.add_to_collection(cid, ["ok.wav", "ok.wav"]) == 1
    finally:
        db.conn.close()
