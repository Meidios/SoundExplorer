"""Real WAV, read-only catalog, offscreen and stdio tests, no installed libraries."""

import asyncio
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_background_search import catalog  # noqa: F401
from test_loop_index import run
from test_mcp import connection, desktop, run_client  # noqa: F401

from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_services.background_search import Worker, snapshot
from soundexplorer_services.preferences import Preferences

ROOT = Path(__file__).resolve().parents[1]


def wav(tmp_path):
    return base64.b64encode((tmp_path / "01.wav").read_bytes()).decode()


def test_no_access_bad_reference_and_expiry(catalog, tmp_path):  # noqa: F811
    from soundexplorer_core.clips import RequestError

    worker = Worker()
    assert worker.call("get_library_permissions", {})["offline_matching"]
    with pytest.raises(RequestError):
        worker.call("register_reference_wav", {"wav_base64": "?"*144})
    with pytest.raises(ValueError):
        worker.call("register_reference_wav", {"path": str(tmp_path / "01.wav")})
    ref = worker.call("register_reference_wav", dict(wav_base64=wav(tmp_path), start_frame=10, end_frame=24010))
    assert ref["start_frame"] == 10 and ref["end_frame"] == 24010
    catalog(mcp_matching=False)
    assert not worker.call("get_library_permissions", {})["offline_matching"]
    with pytest.raises(RequestError):
        worker.call("register_reference_wav", dict(wav_base64=wav(tmp_path)))
    with pytest.raises(RequestError):
        worker.call("search_loop_slices", {})
    assert Preferences(RuntimePaths.discover()).load_config()["mcp_matching"] is False
    catalog(mcp_matching=True)
    with pytest.raises(KeyError):
        worker.call("find_similar_reference", dict(reference_id=ref["reference_id"]))
    catalog(mcp_libraries=[])
    with pytest.raises(RequestError):
        worker.call("register_reference_wav", dict(wav_base64=wav(tmp_path)))


def test_stdio_attached_wav(catalog, tmp_path):  # noqa: F811
    cfg = dict(region_auto=False, region_threshold_db=-65)
    catalog(**cfg)
    _, _, libs, _ = snapshot(RuntimePaths.discover())
    assert run(libs["Default DB"], cfg)["slices"] == 2

    async def check():
        async with connection() as (client, invoke):
            access = await invoke("get_library_permissions")
            assert access["backend"] == "background"
            ref = await invoke("register_reference_wav", wav_base64=wav(tmp_path))
            hits = await invoke("find_similar_reference", reference_id=ref["reference_id"])
            assert hits["results"]
            page = await invoke("search_loop_slices", reference_id=ref["reference_id"])
            assert len(page["results"]) == 2
            best = page["results"][0]
            assert best["name"] == "01.wav" and best["sample_rate"] == 48000
            assert best["start_frame"] < best["end_frame"] <= 48000
            assert "path" not in best and best["tags"]
            assert (await client.call_tool("search_loop_slices", {"libraries": ["Private"]})).isError
            catalog(mcp_libraries=[])
            assert (await client.call_tool("search_loop_slices", {})).isError
    asyncio.run(check())


def test_attachment_cli(catalog, tmp_path):  # noqa: F811
    exe = os.getenv("SE_TEST_MCP_EXE")
    cmd = [exe] if exe else [sys.executable, "-B", str(ROOT / "mcp_stdio.py")]
    cmd.extend(["--match-wav", str(tmp_path / "01.wav"), "--limit", "1"])
    response = subprocess.run(cmd, capture_output=True, timeout=45)
    assert response.returncode == 0, (response.stdout, response.stderr)
    result = json.loads(response.stdout)
    assert result["files"] and result["slices"] == []
    assert "asset_id" not in result["files"][0]


def test_desktop_reference_bytes(desktop, tmp_path):  # noqa: F811
    w = desktop
    assert run(w.db.path, w._settings)["slices"] >= 2

    async def check():
        async with connection() as (_, invoke):
            assert (await invoke("get_library_permissions"))["backend"] == "desktop"
            data = (tmp_path / "金属.wav").read_bytes()
            ref = await invoke("register_reference_wav", wav_base64=base64.b64encode(data).decode(),
                               start_frame=24000, end_frame=48000)
            page = await invoke("search_loop_slices", reference_id=ref["reference_id"])
            hit = page["results"][0]
            assert hit["sample_rate"] == 96000 and hit["segment_id"] != hit["asset_id"]
            assert hit["channels"] == 2 and hit["total_frames"] == 192000
            await invoke("select_segment", segment_id=hit["segment_id"])
            assert (await invoke("get_context"))["selection"] == [hit["start_frame"], hit["end_frame"]]

    run_client(w, check())
