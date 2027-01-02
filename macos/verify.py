"""Run only on a fresh Mac builder after installing the PKG."""
import asyncio
import os
import platform
import plistlib
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.check_rc import check_workflow
from scripts.prepare_audio_check import seed_library
from soundexplorer_services.preferences import Preferences

ROOT = Path(__file__).resolve().parents[1]


async def check_installed_session():
    # The SDK filters the user environment, including TMPDIR.
    env = {k: v for k, v in os.environ.items() if k.startswith("SOUNDEXPLORER_")}
    server = StdioServerParameters(command=str(exe.parent / "SoundExplorer.MCP"), env=env)
    async with stdio_client(server) as (r, w), ClientSession(r, w) as client:
        init = await client.initialize()
        assert init.serverInfo.version == version
        reply = await client.call_tool("get_library_permissions", {})
        assert not reply.isError and "permissions" in reply.structuredContent, reply.content
        libraries = await client.call_tool("list_libraries", {})
        assert not libraries.isError and libraries.structuredContent["libraries"] == ["Default DB"]
        print("PASS installed MCP connected to native desktop and read authorized library")


app = Path("/Applications/SoundExplorer.app")
exe = app / "Contents/MacOS/SoundExplorer"
arch = platform.machine()
version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
assert plistlib.loads((app / "Contents/Info.plist").read_bytes())["CFBundleShortVersionString"] == version
assert (exe.parent / "SoundExplorer.MCP").is_file()
targets = {}
for p in app.rglob("*"):
    if p.is_symlink() or not p.is_file():
        continue
    with p.open("rb") as f:
        if f.read(4).hex() not in {"cffaedfe", "cafebabe", "cafebabf"}:
            continue
    report = subprocess.check_output(["otool", "-arch", arch, "-l", p], text=True)
    matches = re.findall(r"\bminos (\d+(?:\.\d+)+)|LC_VERSION_MIN_MACOSX\s+cmdsize \d+\s+version (\d+(?:\.\d+)+)", report)
    assert matches, p
    targets[p] = tuple(map(int, "".join(matches[0]).split(".")))
print("Mach-O", arch, "main", targets[exe], "count", len(targets), "highest", max(targets.values()),
      max(targets, key=targets.get).name)
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve()
    paths = seed_library(root, False)
    check_workflow(root, [str(exe)], include_long=False)
    subprocess.run(["swiftc", str(ROOT / "macos/window.swift"), "-o", str(root / "window")], check=True)
    prefs = Preferences(paths)
    assert prefs.save_config(dict(auto_play=False, auto_check_updates=False,
                                  mcp_enabled=True, mcp_libraries=["Default DB"]))
    for n in range(2):
        with subprocess.Popen([exe], cwd=root, env=dict(os.environ, QT_QPA_PLATFORM="cocoa")) as proc:
            try:
                subprocess.run([root / "window", str(proc.pid), "wait"], check=True, timeout=60)
                asyncio.run(asyncio.wait_for(check_installed_session(), 40))
                subprocess.run([root / "window", str(proc.pid), "quit"], check=True, timeout=60)
                assert proc.wait(timeout=30) == 0
                print("PASS native Cocoa window and clean quit", n+1)
            finally:
                if proc.poll() is None:
                    proc.terminate()
