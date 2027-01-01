"""Exercise the Bridge installer and three cold starts in a disposable portable REAPER."""

import argparse
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_reaper_mcp import ROOT, prepare_portable, start_portable, wait_for
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_services.automation import Session
from soundexplorer_services.reaper_bridge import context
from soundexplorer_services.reaper_install import BRIDGE

# The pre-existing startup code observes the session but never starts the bridge.
OBSERVER = r"""
local r = reaper
local root = assert(os.getenv("SOUNDEXPLORER_DATA_HOME"))
if r.GetResourcePath():lower() ~= root:lower() then return end
local tag = assert(os.getenv("SE_CHECK_BOOT"))
local deadline = r.time_precise() + 35
local function finish()
  local project, path = r.EnumProjects(-1, "")
  if path:lower() ~= (root.."\\QA.rpp"):lower() or r.EnumProjects(1, "") then return end
  if r.file_exists(root.."/done-"..tag) or r.time_precise() > deadline then
    r.Main_OnCommand(40004, 0)
  else
    r.defer(finish)
  end
end
r.defer(function()
  local file = assert(io.open(root.."/ready-"..tag..".tmp", "wb"))
  file:write(r.GetExtState("SoundExplorer", "BridgeRunning"))
  file:close()
  assert(os.rename(root.."/ready-"..tag..".tmp",root.."/ready-"..tag))
  finish()
end)
return
"""


def check(root, source):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QPushButton

    from soundexplorer_ui.settings import SettingsDialog

    paths = replace(RuntimePaths.discover(), install=root / "SoundExplorer 测试")
    script = paths.install / "integrations/reaper" / BRIDGE
    script.parent.mkdir(parents=True)
    shutil.copyfile(source, script)
    startup = root / "Scripts/__startup.lua"
    startup.parent.mkdir()
    startup.write_bytes(OBSERVER.encode())
    app = QApplication.instance() or QApplication([])
    dialog = SettingsDialog({"reaper_resource_dir": str(root)}, paths=paths)
    dialog.nav.setCurrentItem(dialog.nav.findItems("Integrations", Qt.MatchExactly)[0])
    dialog.show()
    app.processEvents()
    buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
    install = buttons["Install bridge && auto-start"]
    QTest.mouseClick(install, Qt.LeftButton)
    installed = startup.read_bytes()
    assert installed.endswith(OBSERVER.encode()) and installed != OBSERVER.encode()
    QTest.mouseClick(install, Qt.LeftButton)
    assert startup.read_bytes() == installed
    projects = set()
    for tag in ("first", "restart", "disabled"):
        if tag == "disabled":
            QTest.mouseClick(buttons["Disable auto-start"], Qt.LeftButton)
            assert startup.read_bytes() == OBSERVER.encode()
        os.environ["SE_CHECK_BOOT"] = tag
        process = start_portable(root)
        try:
            flag = wait_for(root, "ready-" + tag, 55)
            if tag == "disabled":
                assert flag == ""
            else:
                assert flag == "1"
                state = context(Session(), root / "reaper-v1")
                assert state["project_name"] == "QA.rpp" and not state["tracks"]
                projects.add(state["project_id"])
        finally:
            (root / ("done-" + tag)).touch()
            process.wait(timeout=15)
        assert process.returncode == 0
        actions = (root / "reaper-kb.ini").read_bytes().splitlines()
        assert sum(BRIDGE.encode() in row for row in actions) == 1
        print("PASS", tag, flush=True)
    assert len(projects) == 2
    dialog.reject()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reaper", type=Path)
    parser.add_argument("--bridge", type=Path, default=ROOT / "integrations/reaper" / BRIDGE)
    args = parser.parse_args()
    if sys.platform != "win32" or not __debug__:
        parser.error("Use Windows Python without -O.")
    root = Path(tempfile.mkdtemp(prefix="se-startup-")).resolve()
    print("Evidence:", root, flush=True)
    prepare_portable(root, args.reaper.resolve(strict=True))
    check(root, args.bridge.resolve(strict=True))


if __name__ == "__main__":
    main()
