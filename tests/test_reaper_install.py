import codecs
from pathlib import Path

import pytest
from lupa.lua54 import LuaRuntime
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton

from soundexplorer_services import reaper_install as installer
from soundexplorer_services.reaper_install import BRIDGE, BridgeInstallError, configure_startup, resource_folder

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "integrations/reaper" / BRIDGE


@pytest.fixture
def portable(tmp_path):
    root = tmp_path / "REAPER 便携"
    root.mkdir()
    (root / "reaper.ini").write_bytes(b"[REAPER]\r\n")
    return root


def test_resource_folder_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(installer, "_running_portable", lambda: None)
    assert resource_folder() == tmp_path / "REAPER"
    monkeypatch.setattr(installer, "_running_portable", lambda: tmp_path / "portable")
    assert resource_folder() == tmp_path / "portable"
    assert resource_folder(str(tmp_path / "chosen")) == tmp_path / "chosen"


@pytest.mark.parametrize(
    "user_script",
    [b"", b"-- existing\r\nreturn\r\n", codecs.BOM_UTF8 + b"-- keep\nreturn", b"-- \xb2\xe2\xca\xd4\nreturn\n"],
)
def test_reinstall_preserves_startup_and_backup(portable, user_script):
    startup = portable / "Scripts/__startup.lua"
    if user_script:
        startup.parent.mkdir()
        startup.write_bytes(user_script)
    assert configure_startup(portable, SCRIPT)
    installed = startup.read_bytes()
    assert installed.count(installer.BEGIN) == 1
    if user_script.startswith(codecs.BOM_UTF8):
        assert installed.startswith(codecs.BOM_UTF8)
    assert installed.endswith(user_script.removeprefix(codecs.BOM_UTF8))
    if b"\r\n" in user_script:
        assert b"\n" not in installed.replace(b"\r\n", b"")
    before = startup.stat().st_mtime_ns
    assert not configure_startup(portable, SCRIPT)
    assert startup.stat().st_mtime_ns == before
    backups = list(startup.parent.glob("*.bak"))
    assert [p.read_bytes() for p in backups] == ([user_script] if user_script else [])
    assert configure_startup(portable, None)
    assert startup.read_bytes() == user_script
    assert not configure_startup(portable, None)


def test_startup_executes_once_and_keeps_user_edits(portable):
    startup = portable / "Scripts/__startup.lua"
    startup.parent.mkdir()
    startup.write_bytes(b"user_count = user_count + 1\nreturn\n")
    assert configure_startup(portable, SCRIPT)
    startup.write_bytes(b"-- foreign\n" + startup.read_bytes() + b"-- later edit\n")
    moved = portable / "SoundExplorer 中文 % ' [x]" / BRIDGE
    moved.parent.mkdir()
    moved.write_bytes(SCRIPT.read_bytes())
    assert configure_startup(portable, moved)
    lua = LuaRuntime()
    lua.globals().expected = str(moved)
    lua.execute("""
        user_count, launches, running = 0, 0, ""
        reaper = {
            file_exists = function(path) assert(path == expected) return true end,
            GetExtState = function() return running end,
            AddRemoveReaScript = function(add, section, path, commit)
                assert(add and section == 0 and path == expected and commit)
                return 42
            end,
            Main_OnCommand = function(id, flag)
                assert(id == 42 and flag == 0)
                launches, running = launches + 1, "1"
            end
        }
    """)
    for _ in range(2):
        lua.execute(startup.read_bytes())
    assert lua.globals().launches == 1 and lua.globals().user_count == 2
    assert configure_startup(portable, None)
    assert startup.read_bytes() == b"-- foreign\nuser_count = user_count + 1\nreturn\n-- later edit\n"


def test_duplicate_bridge_does_not_replace_the_active_loop(tmp_path):
    lua = LuaRuntime()
    r = lua.globals()
    r.test_root = str(tmp_path)
    r.list_file = lambda _: None
    lua.execute((ROOT / "tests/reaper_mock.lua").read_bytes())
    lua.execute(SCRIPT.read_bytes())
    lua.execute("first = tick")
    lua.execute(SCRIPT.read_bytes())
    assert lua.eval("first == tick")
    lua.execute("on_exit()")
    lua.execute(SCRIPT.read_bytes())
    assert not lua.eval("first == tick")


@pytest.mark.parametrize("case", ["partial", "duplicate", "custom", "binary", "manual"])
def test_protect_foreign_and_edited_scripts(portable, case):
    startup = portable / "Scripts/__startup.lua"
    configure_startup(portable, SCRIPT)
    valid = startup.read_bytes()
    content = {
        "partial": valid.partition(installer.END)[0],
        "duplicate": valid + valid,
        "custom": valid.replace(b"local script", b"local other"),
        "binary": b"\x00\x00",
        "manual": b'dofile("SoundExplorer_Bridge.lua")',
    }[case]
    startup.write_bytes(content)
    with pytest.raises(BridgeInstallError):
        configure_startup(portable, SCRIPT)
    assert startup.read_bytes() == content
    if case != "manual":
        with pytest.raises(BridgeInstallError):
            configure_startup(portable, None)
        assert startup.read_bytes() == content


def test_missing_installation_is_not_created(tmp_path, portable):
    with pytest.raises(BridgeInstallError, match="reaper.ini"):
        configure_startup(tmp_path, SCRIPT)
    with pytest.raises(BridgeInstallError, match="missing"):
        configure_startup(portable, tmp_path / BRIDGE)
    assert not (tmp_path / "Scripts").exists()
    assert not (portable / "Scripts").exists()


def test_failed_or_racing_write_keeps_existing_file(portable, monkeypatch):
    startup = portable / "Scripts/__startup.lua"
    startup.parent.mkdir()
    startup.write_bytes(b"-- user")

    def deny(self, target):
        raise PermissionError("private")

    monkeypatch.setattr(Path, "replace", deny)
    with pytest.raises(BridgeInstallError, match="permissions"):
        configure_startup(portable, SCRIPT)
    assert startup.read_bytes() == b"-- user"
    read = installer._read

    def edit(path):
        data = read(path)
        startup.write_bytes(b"-- newer")
        return data

    monkeypatch.setattr(installer, "_read", edit)
    with pytest.raises(BridgeInstallError, match="changed"):
        configure_startup(portable, SCRIPT)
    assert startup.read_bytes() == b"-- newer"
    assert not list(startup.parent.glob("*.tmp"))


def test_settings_choose_install_disable_and_save(portable, monkeypatch, tmp_path):
    from soundexplorer_ui import settings

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    monkeypatch.setattr(settings, "resource_folder", lambda _: tmp_path / "missing")
    monkeypatch.setattr(settings.QFileDialog, "getExistingDirectory", lambda *_: str(portable))
    dialog = settings.SettingsDialog({})
    dialog.nav.setCurrentItem(dialog.nav.findItems("Integrations", Qt.MatchExactly)[0])
    dialog.show()
    app.processEvents()
    buttons = dialog.findChildren(QPushButton)
    browse = next(b for b in buttons if b.accessibleName() == "Choose REAPER resource folder")
    QTest.mouseClick(browse, Qt.LeftButton)
    folder = next(line for line in dialog.findChildren(QLineEdit) if line.accessibleName() == "REAPER resource folder")
    assert folder.text() == str(portable)
    startup = portable / "Scripts/__startup.lua"
    assert not startup.exists()
    QTest.mouseClick(next(b for b in buttons if b.text().startswith("Install bridge")), Qt.LeftButton)
    assert installer.BEGIN in startup.read_bytes()
    assert not dialog.fields["mcp_enabled"]() and not dialog.fields["mcp_reaper"]()
    QTest.mouseClick(next(b for b in buttons if b.text() == "Disable auto-start"), Qt.LeftButton)
    assert startup.read_bytes() == b""
    dialog.accept()
    assert dialog.settings["reaper_resource_dir"] == str(portable)
