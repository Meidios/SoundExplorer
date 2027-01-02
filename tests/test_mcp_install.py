import json
import sys
import time
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton
from ruamel.yaml import YAML

from soundexplorer_core import __version__
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_services import mcp_install as installer
from soundexplorer_services.mcp_install import CODEX, HARNESS, InstallError, config_path, inspect_mcp, install_mcp


@pytest.fixture(autouse=True)
def client_homes(tmp_path):
    assert config_path(CODEX) == tmp_path / "codex/config.toml"
    assert config_path(HARNESS) == tmp_path / "dsh/profiles/desktop/cordis.patch.yml"


def write_config(client, data):
    path = config_path(client)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8"))
    return path


def servers(client):
    text = config_path(client).read_text(encoding="utf-8-sig")
    if client == CODEX:
        return tomllib.loads(text)["mcp_servers"]
    rows = YAML(typ="rt").load(text)
    (manager,) = [r for r in rows if r.get("id") == "mcp-manager"]
    return manager["config"]["servers"]


@pytest.mark.parametrize("client", [CODEX, HARNESS])
def test_packaged_server_install_repeat_move_and_missing_file(client, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("SOUNDEXPLORER_DATA_HOME")
    paths = replace(RuntimePaths.discover(), install=tmp_path / "声音 工具 #1")
    with pytest.raises(InstallError, match="missing"):
        install_mcp(client, paths)
    assert not config_path(client).exists()
    for name, expected in [("声音 工具 #1", "Installed"), ("Moved", "Updated")]:
        paths = replace(paths, install=tmp_path / name)
        paths.install.mkdir()
        executable = paths.install / "SoundExplorer.MCP.exe"
        executable.touch()
        state = inspect_mcp(client, paths)
        assert state.action == ("Install" if expected == "Installed" else "Update")
        assert install_mcp(client, paths, expected=state) == expected
        installed = inspect_mcp(client, paths)
        assert installed.status == "Installed" and not installed.action
        assert installed.server_path == str(executable) and not installed.version
        data = {"command": str(executable)}
        if client == HARNESS:
            data["transport"] = "stdio"
        assert servers(client) == {"soundexplorer": data}
        path = config_path(client)
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert install_mcp(client, paths) == "Already installed"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize(
    "client,existing",
    [
        (CODEX, '# keep\r\nmodel = "example"\r\n[mcp_servers.other]\r\ncommand = "original"\r\n'),
        (
            HARNESS,
            "# keep\r\n- id: ui\r\n  config: !!js example\r\n"
            "- id: mcp-manager\r\n  config:\r\n    servers:\r\n      other: {command: original}\r\n",
        ),
    ],
)
def test_merge_preserves_client_settings_and_source_launch(client, existing):
    path = write_config(client, "\ufeff" + existing)
    paths = RuntimePaths.discover()
    assert install_mcp(client, paths) == "Installed"
    data = path.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf# keep\r\n")
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert (b'model = "example"' if client == CODEX else b"!!js example") in data
    entries = servers(client)
    assert entries["other"] == {"command": "original"}
    entry = entries["soundexplorer"]
    assert entry["command"] == sys.executable
    assert entry["args"] == [str(paths.install / "mcp_stdio.py")]
    assert entry["env"] == {"SOUNDEXPLORER_DATA_HOME": str(paths.config.parent)}
    state = inspect_mcp(client, paths)
    assert state.version == __version__ and state.server_path == entry["args"][0]
    assert install_mcp(client, paths) == "Already installed"
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    "client,existing",
    [
        (CODEX, '[mcp_servers.soundexplorer]\ncommand = "something-else"'),
        (CODEX, '[mcp_servers.soundexplorer]\nenabled = false\ncommand = "SoundExplorer.MCP.exe"'),
        (CODEX, '[mcp_servers.soundexplorer]\nurl = "other"'),
        (CODEX, "broken = [private-text"),
        (HARNESS, "- id: mcp-manager\n  config: {servers: {soundexplorer: {command: other}}}"),
        (HARNESS, "- id: mcp-manager\n  disabled: true"),
        (HARNESS, "- id: mcp-manager\n- id: mcp-manager"),
        (HARNESS, "- insert:\n    - id: custom\n      config: {serverName: soundexplorer}"),
        (HARNESS, "- id: other\n  config: &shared {}\n- id: mcp-manager\n  config: *shared"),
        (HARNESS, "wrong: shape"),
        (HARNESS, "- id: [private-text"),
    ],
)
def test_invalid_or_conflicting_config_is_untouched(client, existing, monkeypatch):
    monkeypatch.delenv("SOUNDEXPLORER_DATA_HOME")
    path = write_config(client, existing)
    state = inspect_mcp(client, RuntimePaths.discover())
    assert not state.action and state.message
    assert "private-text" not in repr(state)
    with pytest.raises(InstallError) as failure:
        install_mcp(client, RuntimePaths.discover())
    assert "private-text" not in str(failure.value)
    assert path.read_bytes() == existing.encode()


def test_harness_respects_global_manager_override(tmp_path):
    path = write_config(HARNESS, "# default\n[]\n")
    home = tmp_path / "dsh/cordis.patch.yml"
    home.write_bytes(b"- id: mcp-manager\n  config: {servers: {}}")
    with pytest.raises(InstallError, match="global"):
        install_mcp(HARNESS, RuntimePaths.discover())
    assert path.read_bytes() == b"# default\n[]\n"
    assert home.read_bytes() == b"- id: mcp-manager\n  config: {servers: {}}"


def test_write_failure_or_concurrent_change_never_truncates(monkeypatch):
    path = write_config(CODEX, "# keep\n")

    def denied(self, target):
        raise PermissionError("private-text")

    monkeypatch.setattr(Path, "replace", denied)
    with pytest.raises(InstallError, match="permissions"):
        install_mcp(CODEX, RuntimePaths.discover())
    assert path.read_bytes() == b"# keep\n"
    read = installer._read
    reads = 0

    def concurrent(target):
        nonlocal reads
        reads += 1
        if reads == 2:
            path.write_bytes(b"# edited\n")
        return read(target)

    monkeypatch.setattr(installer, "_read", concurrent)
    with pytest.raises(InstallError, match="changed"):
        install_mcp(CODEX, RuntimePaths.discover())
    assert path.read_bytes() == b"# edited\n"
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("client", [CODEX, HARNESS])
def test_registration_change_and_newer_server_block_update(client, tmp_path, monkeypatch):
    paths = RuntimePaths.discover()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    old = replace(paths, install=tmp_path)
    current = replace(paths, install=tmp_path / "current")
    current.install.mkdir()
    for root in (old.install, current.install):
        (root / "SoundExplorer.MCP.exe").touch()
    before = inspect_mcp(client, current)
    assert before.action == "Install"
    install_mcp(client, old)
    original = config_path(client).read_bytes()
    with pytest.raises(InstallError, match="changed"):
        install_mcp(client, current, expected=before)
    monkeypatch.setattr(
        installer, "_file_version", lambda path: "99.0.0" if path.parent == old.install else __version__
    )
    state = inspect_mcp(client, current)
    assert state.version == "99.0.0" and not state.action
    with pytest.raises(InstallError, match="Update SoundExplorer"):
        install_mcp(client, current)
    assert config_path(client).read_bytes() == original


def test_in_place_upgrade_reads_the_file_without_rewriting_the_profile(tmp_path, monkeypatch):
    paths = replace(RuntimePaths.discover(), install=tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    executable = tmp_path / "SoundExplorer.MCP.exe"
    executable.touch()
    install_mcp(CODEX, paths)
    original = config_path(CODEX).read_bytes()
    monkeypatch.setattr(installer, "_file_version", lambda path: "2.0.14")
    state = inspect_mcp(CODEX, paths)
    assert state.status == "Version mismatch" and not state.action
    assert state.server_path == str(executable) and state.version == "2.0.14"
    monkeypatch.setattr(installer, "_file_version", lambda path: __version__)
    state = inspect_mcp(CODEX, paths)
    assert state.status == "Installed" and not state.action and state.version == __version__
    monkeypatch.delenv("SOUNDEXPLORER_DATA_HOME")
    assert inspect_mcp(CODEX, paths).status == "Profile conflict"
    assert config_path(CODEX).read_bytes() == original


def wait_for_registration(row):
    deadline = time.monotonic() + 5
    while row.registration is None or row.checking:
        assert time.monotonic() < deadline
        QApplication.processEvents()
        time.sleep(0.005)


@pytest.mark.parametrize("client", [CODEX, HARNESS])
@pytest.mark.parametrize("action,result", [("Update", "Updated"), ("Repair", "Repaired")])
def test_settings_switch_registration_and_prompt_restart(client, action, result, tmp_path, monkeypatch):
    from soundexplorer_ui import settings

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    monkeypatch.delenv("SOUNDEXPLORER_DATA_HOME")
    old = tmp_path / "Previous SoundExplorer" / "SoundExplorer.MCP.exe"
    if action == "Update":
        old.parent.mkdir()
        old.touch()
    command = json.dumps(str(old))
    if client == CODEX:
        write_config(client, f"[mcp_servers.soundexplorer]\ncommand = {command}\nstartup_timeout_sec = 20\n")
    else:
        write_config(
            client,
            "- id: mcp-manager\n  config:\n    servers:\n      soundexplorer:\n"
            f"        command: {command}\n        startup_timeout_sec: 20\n",
        )
    monkeypatch.setattr(installer, "_file_version", lambda path: "2.0.14" if path == old else __version__)
    dialog = settings.SettingsDialog({})
    dialog.nav.setCurrentRow(7)
    dialog.show()
    app.processEvents()
    for row in dialog.mcp_clients.values():
        wait_for_registration(row)
    row = dialog.mcp_clients[client]
    assert row.server.toolTip() == str(old)
    assert row.action.isEnabled() and row.action.text() == action
    assert ("v2.0.14" in row.status.text()) == (action == "Update")
    row.action.setFocus()
    QTest.keyClick(row.action, Qt.Key_Space)
    assert row.feedback.isVisible() and f"{result}. Restart {client}" in row.feedback.text()
    assert row.action.isHidden() and row.registration.version == __version__
    entry = servers(client)["soundexplorer"]
    assert entry["startup_timeout_sec"] == 20 and entry["command"] == sys.executable
    assert entry["args"] == [str(dialog.paths.install / "mcp_stdio.py")]
    dialog.reject()


def test_settings_buttons_do_not_grant_access_or_save_other_settings(monkeypatch):
    from soundexplorer_ui import settings

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(settings, "_build_audio_systems", lambda: [])
    dialog = settings.SettingsDialog({}, persist=lambda _: pytest.fail("Unexpected Save"))
    dialog.nav.setCurrentItem(dialog.nav.findItems("Integrations", Qt.MatchExactly)[0])
    dialog.show()
    app.processEvents()
    buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
    assert not any(config_path(client).exists() for client in (CODEX, HARNESS))
    for client in (CODEX, HARNESS):
        row = dialog.mcp_clients[client]
        wait_for_registration(row)
        assert row.action.isVisible() and row.action.text() == "Install"
        QTest.mouseClick(row.action, Qt.LeftButton)
        assert f"Installed. Restart {client}" in row.feedback.text()
        assert row.feedback.isVisible() and not row.action.isVisible()
        assert row.server.toolTip() == str(dialog.paths.install / "mcp_stdio.py")
        assert f"v{__version__}" in row.status.text()
        assert "soundexplorer" in servers(client)
        assert dialog.connection_note.text() == "Offline"
        assert dialog.fields["mcp_enabled"]() and dialog.fields["mcp_background"]()
        for key in ("mcp_audio", "mcp_reaper", "mcp_render", "mcp_collections", "mcp_handoff"):
            assert not dialog.fields[key]()
    QTest.mouseClick(buttons["Copy MCP configuration"], Qt.LeftButton)
    assert json.loads(app.clipboard().text()) == {"mcpServers": servers(CODEX)}
    write_config(CODEX, "invalid = [")
    QTest.mouseClick(buttons["Refresh"], Qt.LeftButton)
    for row in dialog.mcp_clients.values():
        wait_for_registration(row)
    row = dialog.mcp_clients[CODEX]
    assert "Cannot safely merge" in row.detail.text()
    assert row.action.isHidden() and row.feedback.isHidden()
    dialog.reject()
    assert config_path(HARNESS).is_file()
