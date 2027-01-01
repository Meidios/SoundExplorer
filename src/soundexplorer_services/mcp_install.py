"""Register the local stdio command only on an explicit Settings action."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from io import StringIO
from pathlib import Path, PureWindowsPath

from soundexplorer_core import __version__
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import temporary_sibling
from soundexplorer_core.storage import is_network_path

CODEX = "Codex"
HARNESS = "DeepSeek Harness"
SERVER = "soundexplorer"
DATA_HOME = "SOUNDEXPLORER_DATA_HOME"
CONFLICT = "A different soundexplorer entry already exists. Review it in the client."
VERSION = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}(?:rc[0-9]{1,5})?"


class InstallError(Exception):
    """Only static, user-facing messages. Parser exceptions can contain private settings."""


@dataclass(frozen=True)
class Registration:
    status: str
    action: str = ""
    server_path: str = ""
    version: str = ""
    message: str = ""


def server_config(paths: RuntimePaths) -> dict:
    server: dict
    if getattr(sys, "frozen", False):
        server = {"command": str(paths.install / "SoundExplorer.MCP.exe")}
    else:
        python = Path(sys.executable)
        if python.name.lower() == "pythonw.exe":
            python = python.with_name("python.exe")
        server = {"command": str(python), "args": [str(paths.install / "mcp_stdio.py")]}
    if os.environ.get(DATA_HOME):
        server["env"] = {DATA_HOME: str(paths.config.parent)}
    return server


def config_path(client: str) -> Path:
    if client == CODEX:
        root = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        return Path(os.path.expanduser(root)) / "config.toml"
    if client == HARNESS:
        root = os.environ.get("DSH_HOME") or Path.home() / ".dsh"
        return Path(os.path.expanduser(root)) / "profiles" / "desktop" / "cordis.patch.yml"
    raise ValueError("Unknown MCP client")


def _registered_files(entry) -> tuple[Path, ...]:
    """Only expose recognized local launch paths. Never run the configured command."""
    if not isinstance(entry, dict) or "url" in entry or entry.get("transport", "stdio") != "stdio":
        raise InstallError(CONFLICT)
    command = entry.get("command")
    args = entry.get("args", [])
    if not isinstance(command, str) or not isinstance(args, list):
        raise InstallError(CONFLICT)
    name = PureWindowsPath(command).name.lower()
    packaged = name == "soundexplorer.mcp.exe" and not args
    source = (
        name in {"python", "python.exe", "pythonw.exe", "python3"}
        and len(args) == 1
        and isinstance(args[0], str)
        and PureWindowsPath(args[0]).name.lower() == "mcp_stdio.py"
    )
    if not (packaged or source):
        raise InstallError(CONFLICT)
    return tuple(Path(p) for p in (command, *args))


def _file_version(path: Path) -> str:
    if path.suffix.lower() == ".py":
        metadata = path.parent / "src" / "soundexplorer_core" / "__init__.py"
        try:
            with metadata.open(encoding="utf-8") as stream:
                match = re.search(rf"""^__version__\s*=\s*['"]({VERSION})['"]""", stream.read(4096), re.MULTILINE)
            return match[1] if match else ""
        except (OSError, UnicodeError):
            return ""
    if os.name != "nt":
        return ""
    import win32api

    try:
        version = win32api.GetFileVersionInfo(str(path), r"\StringFileInfo\040904B0\ProductVersion")
    except win32api.error:
        return ""  # Older builds did not include a version resource.
    return version if version and re.fullmatch(VERSION, version) else ""


def _version_key(version: str) -> tuple[int, ...]:
    release, _, candidate = version.partition("rc")
    return (*map(int, release.split(".")), int(candidate) if candidate else 65535)


def _inspect(servers, desired) -> Registration:
    if not isinstance(servers, dict):
        raise ValueError
    target = _registered_files(desired)
    files = _registered_files(servers[SERVER]) if SERVER in servers else ()
    path = str(files[-1]) if files else ""
    remote = files != target and any(is_network_path(p) for p in files)
    available = not remote and all(p.is_absolute() and p.is_file() for p in files)
    version = _file_version(files[-1]) if files and available else ""
    if not all(p.is_file() for p in target):
        return Registration(
            "Server missing",
            server_path=path,
            version=version,
            message="MCP server files are missing. Reinstall SoundExplorer.",
        )
    local_version = version if files == target else _file_version(target[-1])
    if local_version and local_version != __version__:
        return Registration(
            "Version mismatch",
            server_path=path,
            version=version,
            message=f"Local MCP is v{local_version}. Reinstall SoundExplorer.",
        )
    if not files:
        return Registration("Not installed", "Install")
    entry = servers[SERVER]
    if entry.get("enabled", True) is not True:
        return Registration(
            "Disabled", server_path=path, version=version, message="Enable the soundexplorer server in the client."
        )
    env = entry.get("env", {})
    if not isinstance(env, dict) or env.get(DATA_HOME) != desired.get("env", {}).get(DATA_HOME):
        return Registration(
            "Profile conflict", server_path=path, version=version, message="Check the data folder in the client."
        )
    if files == target:
        return Registration("Installed", server_path=path, version=version)
    if remote:
        return Registration("Network path", "Update", path)
    if not available:
        return Registration("Path missing", "Repair", path)
    if version and _version_key(version) > _version_key(__version__):
        return Registration("Newer version", server_path=path, version=version, message="Update SoundExplorer first.")
    status = "Update available" if version and version != __version__ else "Different location"
    return Registration(status, "Update", path, version)


def _codex(text):
    import tomlkit

    document = tomlkit.parse(text)
    return document, document.setdefault("mcp_servers", {})


def _patches(text):
    from ruamel.yaml import YAML

    # Round-trip mode preserves comments, quotes and inert Cordis !!js tags.
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    patches = yaml.load(text or "[]")
    if not isinstance(patches, list) or not all(isinstance(row, dict) for row in patches):
        raise ValueError
    return patches


def _check_rows(rows):
    for row in rows:
        config = row.get("config")
        if isinstance(config, dict) and config.get("serverName") == SERVER:
            raise InstallError(CONFLICT)
        if "insert" in row:
            _check_rows(row["insert"])


def _harness(text, home_patch):
    # A home-level override replaces the whole manager config for every profile.
    # Never edit it or claim success for a shadowed desktop entry.
    home = _patches(home_patch)
    _check_rows(home)
    if any(row.get("id") == "mcp-manager" and ("config" in row or row.get("disabled")) for row in home):
        raise InstallError("The global Harness patch controls MCP. Add SoundExplorer in Harness settings.")
    patches = _patches(text)
    _check_rows(patches)
    managers = [row for row in patches if row.get("id") == "mcp-manager"]
    if len(managers) > 1 or (managers and managers[0].get("disabled")):
        raise InstallError("Review the disabled or duplicate MCP manager in Harness settings.")
    if not managers:
        patches.append({"id": "mcp-manager"})
    manager = managers[0] if managers else patches[-1]
    if manager.get("name", "@deepseek-ai/dsh-mcp-manager") != "@deepseek-ai/dsh-mcp-manager":
        raise InstallError("The MCP manager name does not match the desktop profile.")
    servers = manager.setdefault("config", {}).setdefault("servers", {})
    for node in (manager, manager["config"], servers, servers.get(SERVER)):
        if getattr(getattr(node, "anchor", None), "value", None) or getattr(node, "merge", None):
            raise InstallError("The MCP configuration uses shared YAML entries. Edit it in Harness settings.")
    return patches, servers


def _serialize(client, document, servers):
    if client == CODEX:
        import tomlkit

        result = tomlkit.dumps(document)
        if tomllib.loads(result)["mcp_servers"] != servers:
            raise ValueError
        return result
    from ruamel.yaml import YAML

    document.fa.set_block_style()
    output = StringIO()
    yaml = YAML(typ="rt")
    yaml.width = 4096
    yaml.dump(document, output)
    result = output.getvalue()
    # Tagged values in other plugins compare by object identity, even when identical.
    saved = next(row for row in _patches(result) if row.get("id") == "mcp-manager")
    if saved["config"]["servers"][SERVER] != servers[SERVER]:
        raise ValueError
    return result


def _read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _registration(client, paths, *, write=False, expected=None):
    server = server_config(paths)
    path = config_path(client)
    try:
        if not path.is_absolute() or path.is_symlink():
            raise InstallError("Use an absolute client home and a regular configuration file.")
        original = _read(path)
        text = (original or b"").decode("utf-8-sig")
        if client == CODEX:
            document, servers = _codex(text)
        else:
            global_path = path.parents[2] / "cordis.patch.yml"
            global_patch = _read(global_path)
            document, servers = _harness(text, (global_patch or b"").decode("utf-8-sig"))
            server["transport"] = "stdio"
        registration = _inspect(servers, server)
        if not write:
            return registration
        if registration.message:
            raise InstallError(registration.message)
        if expected is not None and registration != expected:
            raise InstallError("Registration changed. Review the current status and try again.")
        if not registration.action:
            return registration
        if SERVER not in servers:
            servers[SERVER] = server
        else:
            entry = servers[SERVER]
            entry["command"] = server["command"]
            if entry.get("args") or "args" in server:
                entry["args"] = server.get("args", [])
        result = _serialize(client, document, servers)
        newline = "\r\n" if "\r\n" in text else "\n"
        encoding = "utf-8-sig" if (original or b"").startswith(b"\xef\xbb\xbf") else "utf-8"
        data = result.replace("\r\n", "\n").replace("\n", newline).encode(encoding)
        path.parent.mkdir(parents=True, exist_ok=True)
        with temporary_sibling(path) as temporary:
            temporary.write_bytes(data)
            if _read(path) != original or (client == HARNESS and _read(global_path) != global_patch):
                raise InstallError("Client settings changed during installation. Try again.")
            temporary.replace(path)
        return registration
    except InstallError:
        raise
    except OSError:
        raise InstallError("Cannot access client settings. Check file permissions and try again.") from None
    except Exception:
        raise InstallError("Cannot safely merge the client configuration. Check its format and try again.") from None


def inspect_mcp(client: str, paths: RuntimePaths) -> Registration:
    try:
        return _registration(client, paths)
    except InstallError as error:
        return Registration("Check configuration", message=str(error))


def install_mcp(client: str, paths: RuntimePaths, *, expected: Registration | None = None) -> str:
    previous = _registration(client, paths, write=True, expected=expected)
    return {"Install": "Installed", "Update": "Updated", "Repair": "Repaired", "": "Already installed"}[previous.action]
