"""Check release versions, frozen modules and data boundaries without launching the app."""

import argparse
import hashlib
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path, PureWindowsPath

from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]
WORKER = "SoundExplorer.Update.exe"
COMMON_FILES = {
    "base_library.zip",
    f"python{sys.version_info.major}{sys.version_info.minor}.dll",
    "icon.ico",
    "PySide6/plugins/platforms/qwindows.dll",
    "soundexplorer_ui/fonts/NotoSansSC.ttf",
    "win32/win32api.pyd",
}
REQUIRED_FILES = COMMON_FILES | {
    WORKER,
    "sqlite3.dll",
    "PySide6/plugins/platforms/qoffscreen.dll",
    "_soundfile_data/libsndfile_x64.dll",
    "_sounddevice_data/portaudio-binaries/libportaudio64bit.dll",
    "_sounddevice_data/portaudio-binaries/libportaudio64bit-asio.dll",
    "soundexplorer_services/ucs_categories.csv",
}
RUNTIME_DIRS = {"cache", "caches", "transfer", "data", "config", "logs", "old", "ucs"}
RUNTIME_SUFFIXES = {
    ".db",
    ".db-journal",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".bak",
    ".tmp",
    ".migrating",
    ".npy",
    ".npz",
    ".log",
    ".json",
    ".jsonl",
    ".wav",
    ".wave",
    ".bwf",
    ".rf64",
    ".flac",
    ".mp3",
    ".ogg",
    ".opus",
    ".aif",
    ".aiff",
    ".m4a",
}

REQUIRED_MODULES = {
    "soundexplorer_core.maintenance",
    "soundexplorer_core.monitor",
    "soundexplorer_core.studio",
    "soundexplorer_services.delivery",
    "soundexplorer_ui.analyzer",
    "soundexplorer_ui.batch",
    "soundexplorer_ui.delivery",
    "soundexplorer_ui.discovery",
    "soundexplorer_ui.listening",
    "soundexplorer_ui.management",
    "soundexplorer_ui.metadata_tools",
    "soundexplorer_ui.spotting",
    "soundexplorer_services.updates",
    "soundexplorer_services.update_policy",
    "soundexplorer_ui.update_check",
    "soundexplorer_ui.update_dialog",
    "soundexplorer_ui.update_progress",
    "soundexplorer_services.update_install",
    "soundexplorer_services.term_search",
    "soundexplorer_ui.local_search",
    "soundexplorer_ui.ucs_review",
    "soundexplorer_ui.loop_dialog",
    "soundexplorer_core.clips",
    "soundexplorer_core.events",
    "soundexplorer_services.automation",
    "soundexplorer_services.mcp_install",
    "tomlkit",
    "ruamel.yaml",
    "soundexplorer_services.reaper_bridge",
    "soundexplorer_services.reaper_install",
    "soundexplorer_ui.automation_session",
    "soundexplorer_mcp.schema",
    "soundexplorer_core.migration",
    "soundexplorer_core.runtime",
    "soundexplorer_core.safety",
    "soundexplorer_core.storage",
    "soundexplorer_core.analysis",
    "soundexplorer_core.regions",
    "soundexplorer_core.processing",
    "soundexplorer_core.search_language",
    "soundexplorer_ui.equalizer",
    "scipy.signal",
    "soundexplorer_services.preferences",
    "soundexplorer_services.preview",
    "soundexplorer_services.search",
    "soundexplorer_services.workers",
    "soundexplorer_services.file_tasks",
    "soundexplorer_services.transfer_files",
    "soundexplorer_ui.startup",
    "soundexplorer_ui.audition",
    "soundexplorer_ui.library_work",
    "soundexplorer_ui.lifecycle",
    "soundexplorer_ui.search_session",
    "soundexplorer_ui.results",
    "soundexplorer_ui.waveform",
}


def windows_version(version: str) -> str:
    part = r"(?:0|[1-9][0-9]{0,4})"
    match = re.fullmatch(rf"({part}\.{part}\.{part})(?:rc([1-9][0-9]{{0,4}}))?", version)
    if not match or max(map(int, match[1].split("."))) > 65535:
        raise ValueError("Expected X.Y.Z or X.Y.ZrcN with Windows-compatible numbers")
    base, candidate = match.groups()
    # Preserve the existing 2.x resources. From 3.0, the final build sorts after all RCs.
    if int(base.split(".")[0]) < 3:
        if candidate:
            raise ValueError("RC numbering starts at 3.0")
        return f"{base}.0"
    if candidate and int(candidate) >= 65535:
        raise ValueError("RC number must be between 1 and 65534")
    return f"{base}.{candidate or 65535}"


def check_version(version: str, root: Path = ROOT) -> str:
    number = windows_version(version)
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    packages = [item["version"] for item in lock["package"] if item["name"] == project["name"]]
    if project["version"] != version or packages != [version]:
        raise ValueError("Project or lockfile version mismatch")
    for name, pattern, expected in (
        ("src/soundexplorer_core/__init__.py", r'^__version__\s*=\s*"([^"]+)"', version),
        ("installer/SoundExplorer.iss", r'^\s*#define AppVersion "([^"]+)"', version),
        ("installer/SoundExplorer.iss", r'^\s*#define AppVersionNumber "([^"]+)"', number),
        ("scripts/build_release.ps1", r'^\s*param\(\[string\]\$Version = "([^"]+)"', version),
    ):
        matches = re.findall(pattern, (root / name).read_text(encoding="utf-8-sig"), re.MULTILINE)
        if matches != [expected]:
            raise ValueError(f"Version mismatch in {name}")
    return number


def check_entries(entries):
    for entry in entries:
        path = PureWindowsPath(entry.casefold())
        if path.anchor or ".." in path.parts:
            raise ValueError(f"Unexpected frozen path: {entry}")
        if path.suffix in RUNTIME_SUFFIXES or ".bak" in path.suffixes or RUNTIME_DIRS.intersection(path.parts[:-1]):
            raise ValueError(f"Unexpected runtime file in frozen app: {entry}")
        if re.fullmatch(r"icu(?:dt|in|uc)\d*\.dll", path.name):
            raise ValueError(f"Unexpected ICU library in frozen app: {entry}")


def check_files(entries, read):
    # Allow only the two upstream build inventories, byte-for-byte. Keep the
    # general ban on JSON files, including ones under arbitrary dist-info paths.
    dist = importlib.metadata.distribution("cryptography")
    inventories = {
        f"cryptography-{dist.version}.dist-info/sboms/{name}"
        for name in ("cryptography-rust.cyclonedx.json", "sbom.json")
    }
    for entry in entries:
        path = entry.replace("\\", "/")
        if path in inventories:
            if read(entry) != dist.locate_file(path).read_bytes():
                raise ValueError(f"Unexpected inventory contents: {entry}")
        else:
            check_entries([entry])


def check_payload(archive):
    check_files(archive.toc, archive.extract)


def runtime_files(directory):
    if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
        raise ValueError(f"Missing or linked runtime directory: {directory}")
    for item in directory.iterdir():
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"Linked runtime component: {item}")
        if item.is_dir():
            yield from runtime_files(item)
        elif item.is_file():
            yield item
        else:
            raise ValueError(f"Invalid runtime component: {item}")


def check_modules(archive, required):
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    missing = required.difference(modules)
    if missing:
        raise ValueError(f"Missing frozen modules: {sorted(missing)}")
    unwanted = {"mypy", "pytest", "setuptools"}.intersection(modules)
    if unwanted:
        raise ValueError(f"Unexpected development modules: {sorted(unwanted)}")


def check_archive(filename):
    runtime = Path(filename).parent / "_internal"
    files = {item.relative_to(runtime).as_posix(): item for item in runtime_files(runtime)}
    check_files(files, lambda entry: files[entry].read_bytes())
    missing = REQUIRED_FILES.difference(files)
    if missing:
        raise ValueError(f"Missing frozen resources: {sorted(missing)}")
    archive = CArchiveReader(str(filename))
    check_payload(archive)
    if any(entry[-1] in ("b", "x") for entry in archive.toc.values()):
        raise ValueError("Expected a directory build, not an embedded runtime")
    check_modules(archive, REQUIRED_MODULES)
    with files[WORKER].open("rb") as stream:
        identity = hashlib.file_digest(stream, "sha256").hexdigest().encode("ascii")
    if identity not in archive.extract("soundexplorer_worker_identity"):
        raise ValueError("The update helper does not match the application")
    worker = CArchiveReader(str(files[WORKER]))
    check_payload(worker)
    check_modules(worker, {"soundexplorer_services.update_install", "soundexplorer_services.updates", "cryptography"})
    missing = (COMMON_FILES | {"update_progress"}).difference(name.replace("\\", "/") for name in worker.toc)
    if missing:
        raise ValueError(f"Missing standalone update resources: {sorted(missing)}")
    print(f"Checked {len(files)} runtime files, {len(REQUIRED_MODULES)} application modules and standalone update helper")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version-check")
    parser.add_argument("archive", nargs="?")
    args = parser.parse_args()
    if not args.version_check and not args.archive:
        parser.error("expected an archive or --version-check")
    try:
        if args.version_check:
            print(check_version(args.version_check))
        if args.archive:
            check_archive(args.archive)
    except ValueError as error:
        sys.exit(str(error))
