"""Package the Windows build inputs and stage matching offline notices."""

import argparse
import hashlib
import re
import subprocess
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from scripts.check_frozen import ROOT, check_version
from scripts.collect_licenses import COLLECTION, packages

NOTICES = ("LICENSE", "THIRD_PARTY_NOTICES.md", COLLECTION)
GPL_SHA256 = "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986"
INPUTS = (
    ".gitattributes", ".gitignore", ".python-version", "CONTRIBUTING.md", "README.md",
    "SoundExplorer.spec", "icon.ico", "mcp_stdio.py", "pyproject.toml", "soundexplorer.py", "uv.lock",
    "docs/architecture.md", "docs/mcp.md", "docs/search-syntax.zh-CN.md", "docs/source-downloads.md",
    "docs/upgrade-rollback-3.0.md", "installer/SoundExplorer.iss", "integrations/reaper/SoundExplorer_Bridge.lua",
    "scripts/build_release.ps1", "scripts/build_source.py", "scripts/check_frozen.py", "scripts/collect_licenses.py",
    "scripts/Start-SoundExplorer-Beta.cmd", "scripts/check_reaper_mcp.lua", "tests/conftest.py", "tests/reaper_mock.lua",
    "src/soundexplorer_services/ucs_categories.csv", "src/soundexplorer_ui/LICENSE-lucide.txt",
)
PATTERNS = (
    "src/soundexplorer_core/*.py", "src/soundexplorer_mcp/*.py", "src/soundexplorer_services/*.py",
    "src/soundexplorer_ui/*.py", "src/soundexplorer_ui/*.svg", "src/soundexplorer_ui/fonts/*.ttf",
    "src/soundexplorer_ui/fonts/*-MIT.txt", "src/soundexplorer_ui/fonts/*-OFL.txt",
    "scripts/*.py", "tests/test_*.py",
)


def source_notice(version: str) -> bytes:
    url = f"https://github.com/Meidios/SoundExplorer/releases/download/v{version}/SoundExplorer-{version}-Source.zip"
    return (
        f"SoundExplorer {version} | 对应版本源码 / Source code\n{url}\n\n"
        "Copyright (C) MEI (Meidios) and SoundExplorer contributors\n"
        "SoundExplorer is free software under the GNU General Public License, version 3 only "
        "(GPL-3.0-only), without warranty to the extent permitted by law. See LICENSE.\n"
        "本程序按 GNU GPL 第 3 版（仅限该版）授权，在法律允许范围内不提供担保。\n"
        "第三方组件及其源码 / Third-party terms and sources: THIRD_PARTY_NOTICES.md, "
        "THIRD_PARTY_LICENSES.txt and the uv.lock in the source archive.\n"
        "Build on Windows x64 with Python 3.13, uv and Inno Setup 6:\n"
        "  uv sync --locked --dev\n  .\\scripts\\build_release.ps1 -VerifyOnly\n"
    ).encode()


def checked_read(root: Path, name: str) -> bytes:
    path = root / name
    for part in (path, *path.parents):
        if part == root:
            break
        if part.is_symlink() or part.is_junction():
            raise ValueError(f"Linked source path: {name}")
    if not path.is_file():
        raise ValueError(f"Missing source file: {name}")
    return path.read_bytes()


def release_notices(root: Path, version: str) -> dict[str, bytes]:
    notices = {name: checked_read(root, name) for name in NOTICES}
    if hashlib.sha256(notices["LICENSE"].replace(b"\r\n", b"\n")).hexdigest() != GPL_SHA256:
        raise ValueError("Expected the complete GPLv3 license")
    if b"GPL-3.0-only" not in notices["THIRD_PARTY_NOTICES.md"]:
        raise ValueError("Missing GPL-3.0-only declaration")
    inventory = re.findall(r"^Package: (.+?)==(\S+)", notices[COLLECTION].decode(), re.MULTILINE)
    if sorted(inventory) != sorted(packages(root).items()):
        raise ValueError("Third-party notices do not match uv.lock; review and run scripts/collect_licenses.py")
    return {**notices, "SOURCE.txt": source_notice(version)}


def source_files(root: Path, version: str) -> dict[str, bytes]:
    check_version(version, root)
    project = tomllib.loads(checked_read(root, "pyproject.toml").decode())["project"]
    if project.get("license") != "GPL-3.0-only" or project.get("license-files") != list(NOTICES):
        raise ValueError("Missing project license metadata")
    names = {*INPUTS, f"docs/release-notes-{version}.md"}
    discovered = {path.relative_to(root).as_posix() for pattern in PATTERNS for path in root.glob(pattern)}
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            ["git", "-C", str(root), "ls-files", "-z", "--", "src", "scripts", "tests"]
        ).decode().split("\0")
        unexpected = discovered.difference(tracked, names)
        if unexpected:
            raise ValueError(f"Review untracked source files before packaging: {sorted(unexpected)}")
    names.update(discovered)
    for path in (root / "src").rglob("*.py"):
        if path.relative_to(root).as_posix() not in names:
            raise ValueError(f"Source package does not cover {path.name}")
    for path in (root / "src/soundexplorer_ui/fonts").iterdir():
        if path.relative_to(root).as_posix() not in names:
            raise ValueError(f"Unexpected bundled font resource: {path.name}")
    files = release_notices(root, version)
    for name in sorted(names):
        files[name] = checked_read(root, name)
        if name.startswith("src/") and name.endswith(".txt") and name.encode() not in files[COLLECTION]:
            raise ValueError(f"Missing offline notice for {name}")
    return files


def build(root: Path, output: Path, version: str, verify: bool = False) -> None:
    files = source_files(root, version)
    prefix = f"SoundExplorer-{version}-Source"
    archive = output / "release" / f"{prefix}.zip"
    licenses = output / "staging" / "licenses"
    if not verify:
        licenses.mkdir()
        with ZipFile(archive, "x") as bundle:
            for name, data in sorted(files.items()):
                bundle.writestr(ZipInfo(f"{prefix}/{name}"), data, compress_type=ZIP_DEFLATED)
        for name in (*NOTICES, "SOURCE.txt"):
            (licenses / name).write_bytes(files[name])
        return
    with ZipFile(archive) as bundle:
        if sorted(bundle.namelist()) != sorted(f"{prefix}/{name}" for name in files):
            raise ValueError("Source ZIP file list changed during the build")
        for name, data in files.items():
            if bundle.read(f"{prefix}/{name}") != data:
                raise ValueError(f"Source changed during the build: {name}")
    for name in (*NOTICES, "SOURCE.txt"):
        if checked_read(licenses, name) != files[name]:
            raise ValueError(f"Staged license changed: {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    build(ROOT, args.output, args.version, args.verify)
