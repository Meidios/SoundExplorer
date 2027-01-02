"""No running desktop, private catalog for every session."""

import asyncio
import json
from contextlib import closing
from multiprocessing import Pipe
from threading import Thread

import numpy as np
import pytest
import soundfile as sf
from test_frontend import mapped_sound
from test_mcp import connection, desktop, run_client  # noqa: F401

from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.storage import DBManager
from soundexplorer_mcp.background import Background
from soundexplorer_mcp.background import enabled as background_enabled
from soundexplorer_services.background_search import Worker, run_worker
from soundexplorer_services.preferences import Preferences


@pytest.fixture
def catalog(tmp_path):
    paths = RuntimePaths.discover()
    paths.ensure_writable_directories()
    folder = tmp_path / "素材库"
    manager = DBManager(str(folder))
    items = []
    for n, signal in enumerate((np.sin(np.arange(48000) * .05) * .2,
                                np.random.default_rng(7).normal(0, .2, 48000))):
        path = tmp_path / f"0{n + 1}.wav"
        sf.write(path, signal, 48000)
        stat = path.stat()
        row = mapped_sound(path, n)
        row.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns, dur=1.)
        items.append(row)
    for name in ("Default DB", "Private"):
        db = manager.create(name)
        db.upsert_many(items)
        db.conn.close()
    manager.close_path_checks()
    manager._meta.close()
    preferences = Preferences(paths)

    def allow(**changes):
        settings = dict(mcp_enabled=True, mcp_background=True, mcp_libraries=["Default DB"], db_dir=str(folder))
        settings.update(changes)
        assert preferences.save_config(settings)

    allow()
    return allow


def message(tool, **args):
    return json.dumps(dict(tool=tool, args=args)).encode()


def test_connection_defaults_and_persisted_opt_out():
    paths = RuntimePaths.discover()
    paths.ensure_writable_directories()
    preferences = Preferences(paths)
    default = preferences.load_config()
    assert default["mcp_enabled"] is True and default["mcp_background"] is True
    assert not default["mcp_libraries"]
    assert not any(default["mcp_" + k] for k in ("collections", "audio", "handoff", "reaper", "render"))
    for enabled, background in ((False, False), (True, False), (False, True)):
        assert preferences.save_config(dict(default, mcp_enabled=enabled, mcp_background=background))
        loaded = preferences.load_config()
        assert (loaded["mcp_enabled"], loaded["mcp_background"]) == (enabled, background)
        assert not background_enabled()
    paths.config_file.write_text("{", encoding="utf-8")
    damaged = preferences.load_config()
    assert not damaged["mcp_enabled"] and not damaged["mcp_background"] and not background_enabled()


@pytest.mark.parametrize("changes,expected", [
    ({}, (True, True)),
    ({"mcp_background": False}, (True, True)),
    ({"mcp_enabled": True, "mcp_background": False}, (True, False)),
    ({"mcp_enabled": True, "mcp_libraries": ["Default DB"]}, (True, True)),
    ({"mcp_libraries": ["Default DB"]}, (False, True)),
    ({"mcp_background": False, "mcp_reaper": True}, (False, False)),
    ({"mcp_background": False, "mcp_workspace": False}, (False, False)),
    ({"mcp_enabled": "yes", "mcp_background": True}, (False, True)),
])
def test_legacy_switches_are_consistent(catalog, changes, expected):
    paths = RuntimePaths.discover()
    saved = json.loads(paths.config_file.read_text(encoding="utf-8"))
    saved.update(config_version=3, mcp_enabled=False, mcp_libraries=[])
    saved.pop("mcp_background")
    saved.update(changes)
    paths.config_file.write_text(json.dumps(saved), encoding="utf-8")
    preferences = Preferences(paths)
    cfg = preferences.load_config()
    assert (cfg["mcp_enabled"], cfg["mcp_background"]) == expected
    assert cfg["mcp_libraries"] == saved["mcp_libraries"]
    assert background_enabled() == all(expected)
    worker = Worker()
    try:
        reply = json.loads(worker.reply(message("list_libraries")))
        if all(expected):
            assert reply["libraries"] == saved["mcp_libraries"]
            if not reply["libraries"]:
                assert "error" in json.loads(worker.reply(message("search_sounds")))
        else:
            assert "error" in reply
    finally:
        worker.reset()
    assert preferences.save_config(cfg)
    reopened = preferences.load_config()
    assert (reopened["mcp_enabled"], reopened["mcp_background"]) == expected
    assert reopened["mcp_libraries"] == saved["mcp_libraries"]


def test_background_opt_out_and_session_expiry(catalog):
    catalog(mcp_background=False)
    with closing(Background()) as bridge:
        name = "get_library_permissions"
        assert "error" in bridge.request(name, message(name))
        catalog()
        assert "error" in bridge.request("show_results", b"{}")
        assert bridge.process is None
    parent, child = Pipe()
    with parent:
        thread = Thread(target=run_worker, args=(child,), kwargs={"idle": .3}, daemon=True)
        thread.start()
        parent.send_bytes(message(name))
        assert parent.poll(4)
        assert json.loads(parent.recv_bytes())["idle_timeout_sec"] == 90
        thread.join(4)
        assert not thread.is_alive() and child.closed


def test_worker_revocation_and_denied_operations(catalog):
    worker = Worker()
    try:
        def call(name, **args):
            return json.loads(worker.reply(message(name, **args)))
        assert "error" in call("search_sounds", libraries=["Private"])
        key = call("search_sounds")["results"][0]["asset_id"]
        assert "error" in call("show_results", asset_ids=[key])
        catalog(mcp_libraries=[])
        assert "error" in call("inspect_sounds", asset_ids=[key])
        catalog()
        assert "error" in call("inspect_sounds", asset_ids=[key])
    finally:
        worker.reset()


def test_headless_stdio(catalog):
    async def check():
        async with connection() as (client, run):
            access = await run("get_library_permissions")
            assert access["backend"] == "background" and not any(access["permissions"].values())
            assert (await run("list_libraries"))["libraries"] == ["Default DB"]
            assert (await run("get_context"))["selected_count"] == 0
            page = await run("search_sounds", query="01")
            assert len(page["results"]) == 1
            ids = [page["results"][0]["asset_id"]]
            assert (await run("inspect_sounds", asset_ids=ids))["results"][0]["name"] == "01.wav"
            assert (await client.call_tool("show_results", {"asset_ids": ids})).isError
            catalog(mcp_libraries=[])
            assert (await client.call_tool("inspect_sounds", {"asset_ids": ids})).isError
            catalog(mcp_enabled=False)
            assert (await client.call_tool("list_libraries", {})).isError
    asyncio.run(check())
