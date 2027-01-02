from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _assigned_string(source: str, name: str) -> str:
    module = ast.parse(source)
    for node in module.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == name and isinstance(node.value, ast.Constant):
            assert isinstance(node.value.value, str)
            return node.value.value
    raise AssertionError(f"Missing string assignment for {name}")


def test_windows_process_and_shortcut_identity_stay_aligned() -> None:
    entry = (ROOT / "soundexplorer.py").read_text(encoding="utf-8")
    application = (ROOT / "src/soundexplorer_ui/startup.py").read_text(encoding="utf-8")
    assert entry.index("app = create_application(sys.argv)") < entry.index("import sounddevice as sd")
    installer = (ROOT / "installer" / "SoundExplorer.iss").read_text(encoding="utf-8")

    app_id = _assigned_string(application, "WINDOWS_APP_USER_MODEL_ID")
    assert app_id == "SoundExplorer"
    assert "SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_USER_MODEL_ID)" in application
    assert f'#define AppUserModelID "{app_id}"' in installer

    shortcut_lines = [line for line in installer.splitlines() if line.startswith('Name: "{auto')]
    assert len(shortcut_lines) == 2
    for line in shortcut_lines:
        assert 'IconFilename: "{app}\\SoundExplorer.exe"' in line
        assert 'AppUserModelID: "{#AppUserModelID}"' in line


def test_embedded_runtime_files_are_rejected():
    import pytest

    from scripts.check_frozen import check_entries

    check_entries(["icon.ico", "PySide6/plugins/platforms/qwindows.dll", "_soundfile_data/libsndfile_x64.dll"])
    for name in (
        r"config\layout.dat",
        "old/library.DB",
        "old/db.db-wal",
        "old-stash/library.db-journal",
        "library.db.pre-v5.bak.1",
        "scratch/library.db.migrating",
        "preview.fast.npy",
        "analysis.npz",
        "UCS/raw.csv",
        "Transfer/test.tmp",
        "mix.AIFF",
        "history.json",
    ):
        with pytest.raises(ValueError, match="runtime file"):
            check_entries(["icon.ico", name])
    with pytest.raises(ValueError, match="ICU"):
        check_entries(["PySide6/icuuc.dll"])


def test_only_original_dependency_inventories_are_allowed():
    from importlib.metadata import distribution
    from types import SimpleNamespace

    import pytest

    from scripts.check_frozen import check_payload

    dist = distribution("cryptography")
    inventory = f"cryptography-{dist.version}.dist-info/sboms/sbom.json"
    archive = SimpleNamespace(toc=[inventory], extract=lambda entry: dist.locate_file(entry).read_bytes())
    check_payload(archive)
    archive.extract = lambda entry: b"{}"
    with pytest.raises(ValueError, match="contents"):
        check_payload(archive)
    archive.toc = [inventory.replace("sbom.json", "config.json")]
    with pytest.raises(ValueError, match="runtime file"):
        check_payload(archive)


def test_version_sources_agree_and_invalid_overrides_are_rejected():
    import pytest

    from scripts.check_frozen import check_version
    from soundexplorer_core import __version__

    check_version(__version__)
    assert (ROOT / "docs" / f"release-notes-{__version__}.md").is_file()
    for value in ("2.0", "1.0.65536", "01.2.3", "3.0.rc", "1.2.3\n", "0.0.0"):
        with pytest.raises(ValueError):
            check_version(value)


def test_release_candidate_resources_keep_the_version_order():
    import pytest

    from scripts.check_frozen import windows_version

    assert windows_version("2.0.14") == "2.0.14.0"
    assert windows_version("3.0.0rc1") == "3.0.0.1"
    assert windows_version("3.0.0rc2") == "3.0.0.2"
    assert windows_version("3.0.0") == "3.0.0.65535"
    for version in ("3.0.0rc", "3.0.0rc0", "3.0.0rc01", "3.0.0rc65535", "3.0.0rc1\n", "3.0.0rc1/other", "3.0.65536rc1"):
        with pytest.raises(ValueError):
            windows_version(version)


def test_verification_build_skips_launch_and_preserves_install_identity():
    build = (ROOT / "scripts/build_release.ps1").read_text(encoding="utf-8")
    assert build.index("--version-check") < build.index("Remove-Item")
    assert build.index("if ($VerifyOnly) {\n    $Isolated = $true") < build.index("$OutputRoot = $ProjectRoot")
    start = build.index("if (-not $VerifyOnly) {")
    end = build.index("Copy-Item -LiteralPath $Exe")
    for command in ("Start-Process", "Stop-Process", "Get-CimInstance", "Get-Process", "Add-Type"):
        assert command in build[start:end] and command not in build[:start] + build[end:]
    installer = (ROOT / "installer/SoundExplorer.iss").read_text(encoding="utf-8")
    assert "AppId={{E19335C1-3565-4A8F-AC0C-8A0D5AE7C1E0}" in installer
    assert "PrivilegesRequired=lowest" in installer
    assert r"DefaultDirName={localappdata}\Programs\SoundExplorer" in installer
    assert "VersionInfoTextVersion={#AppVersion}" in installer
    assert "VersionInfoProductTextVersion={#AppVersion}" in installer
    assert "[InstallDelete]" not in installer and "[UninstallDelete]" not in installer
    assert "CloseApplications=yes" in installer.splitlines()
    assert "CloseApplicationsFilterExcludes=SoundExplorer.MCP.exe" in installer.splitlines()
    assert "ReplaceFileW@kernel32.dll" in installer
    assert "procedure DeinitializeSetup" in installer
    sources = [line for line in installer.splitlines() if line.startswith("Source:")]
    assert sources == [
        r'Source: "{#ExtractFileDir(SourceExe)}\SoundExplorer.MCP.exe"; DestDir: "{app}"; Flags: onlyifdoesntexist',
        r'Source: "{#ExtractFileDir(SourceExe)}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs',
        'Source: "{#SourceExe}"; DestDir: "{app}"; Flags: ignoreversion',
        r'Source: "{#ExtractFileDir(SourceExe)}\SoundExplorer_Bridge.lua"; DestDir: "{app}\integrations\reaper"; Flags: ignoreversion',
    ] + [
        rf'Source: "{{#ExtractFileDir(SourceExe)}}\licenses\{name}"; DestDir: "{{app}}\licenses"; Flags: ignoreversion'
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "THIRD_PARTY_LICENSES.txt", "SOURCE.txt")
    ]
    assert build.index("-m scripts.build_source") < build.index("-m PyInstaller")
    assert build.index("$OutputRoot --verify") > build.index("& $Iscc")
    assert '"release\\$SourceZip"' in build
    assert "$_.Name -eq $SourceZip" in build


def test_source_zip_matches_installer_and_rebuilds_without_git(tmp_path):
    from zipfile import ZipFile

    import pytest

    from scripts.build_source import NOTICES, build, source_files
    from soundexplorer_core import __version__

    (tmp_path / "release").mkdir()
    (tmp_path / "staging").mkdir()
    build(ROOT, tmp_path, __version__)
    build(ROOT, tmp_path, __version__, verify=True)
    prefix = f"SoundExplorer-{__version__}-Source"
    staged = tmp_path / "staging/licenses"
    with ZipFile(tmp_path / "release" / f"{prefix}.zip") as bundle:
        assert set(path.name for path in staged.iterdir()) == {*NOTICES, "SOURCE.txt"}
        for path in staged.iterdir():
            assert bundle.read(f"{prefix}/{path.name}") == path.read_bytes()
        notice = (staged / "SOURCE.txt").read_text(encoding="utf-8")
        assert "GPL-3.0-only" in notice
        assert f"https://github.com/Meidios/SoundExplorer/releases/download/v{__version__}/{prefix}.zip" in notice
        for name in ("uv.lock", "scripts/build_release.ps1", "installer/SoundExplorer.iss", "soundexplorer.py",
                     "mcp_stdio.py", "SoundExplorer.spec", "integrations/reaper/SoundExplorer_Bridge.lua"):
            assert bundle.read(f"{prefix}/{name}") == (ROOT / name).read_bytes()
        bundle.extractall(tmp_path)

    unpacked = tmp_path / prefix
    for name in ("TODO.md", ".env", "private.py", "src/soundexplorer_ui/user.wav",
                 "docs/private.md", "scripts/private.key", "tests/library.sqlite"):
        (unpacked / name).write_text("not public", encoding="utf-8")
    assert source_files(unpacked, __version__) == source_files(ROOT, __version__)
    (staged / "SOURCE.txt").write_text("stale", encoding="utf-8")
    with pytest.raises(ValueError, match="Staged license"):
        build(unpacked, tmp_path, __version__, verify=True)
    (unpacked / "soundexplorer.py").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Source changed"):
        build(unpacked, tmp_path, __version__, verify=True)


def test_release_notices_reject_missing_files_and_dependency_drift(tmp_path):
    import shutil

    import pytest

    from scripts.build_source import COLLECTION, NOTICES, release_notices
    from soundexplorer_core import __version__

    for name in (*NOTICES, "uv.lock"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    release_notices(tmp_path, __version__)
    with pytest.raises(ValueError, match="Missing source file"):
        release_notices(tmp_path / "missing", __version__)
    with (tmp_path / COLLECTION).open("a", encoding="utf-8") as stream:
        stream.write("\nPackage: obsolete==1.0\n")
    with pytest.raises(ValueError, match="uv.lock"):
        release_notices(tmp_path, __version__)
    (tmp_path / "LICENSE").write_text("GPL", encoding="utf-8")
    with pytest.raises(ValueError, match="complete GPLv3"):
        release_notices(tmp_path, __version__)


def test_bootstrap_always_releases_font_timer(monkeypatch):
    import sys
    from unittest.mock import MagicMock, call

    import pytest

    from soundexplorer_ui import startup

    fake = MagicMock()
    app = fake.return_value
    monkeypatch.setattr(startup, "QApplication", fake)
    timer = MagicMock()
    monkeypatch.setattr(startup, "Timer", timer)
    app.platformName.return_value = "offscreen"
    assert startup.create_application([]) is app
    timer.assert_not_called()

    app.platformName.return_value = "windows"
    monkeypatch.setitem(sys.modules, "sounddevice", MagicMock())
    assert startup.create_application([]) is app
    assert timer.return_value.method_calls == [call.start(), call.cancel(), call.join()]
    timer.reset_mock()
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    with pytest.raises(ModuleNotFoundError):
        startup.create_application([])
    assert timer.return_value.method_calls == [call.start(), call.cancel(), call.join()]


def test_offscreen_check_requires_a_scoped_kit(monkeypatch, tmp_path):
    import pytest

    from soundexplorer_ui.startup import prepare_offscreen_check

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="2"):
        prepare_offscreen_check(["--check-offscreen"])
    base = tmp_path / "beta-runtime"
    for kind, leaf in (("DATA", "data-home"), ("TRANSFER", "transfer"), ("LEGACY", "empty-legacy")):
        monkeypatch.setenv(f"SOUNDEXPLORER_{kind}_HOME", str(base / leaf))
    config = base / "data-home" / "config" / "soundexplorer_config.json"
    config.parent.mkdir(parents=True)
    for value in ("{", "{}", '{"auto_play":true}', '{"auto_play":false,"db_dir":"other"}'):
        config.write_text(value, encoding="utf-8")
        with pytest.raises(SystemExit, match="2"):
            prepare_offscreen_check(["--check-offscreen"])
    config.write_text('{"auto_play":false}', encoding="utf-8")
    with pytest.raises(SystemExit, match="2"):
        prepare_offscreen_check(["--check-offscreen", "-platform", "windows"])
    with pytest.raises(SystemExit, match="2"):
        prepare_offscreen_check(["--benchmark-startup"], native=True)
    config.write_text('{"auto_play":false,"mcp_enabled":true}', encoding="utf-8")
    with pytest.raises(SystemExit, match="2"):
        prepare_offscreen_check(["--check-offscreen"])
    config.write_text('{"auto_play":false}', encoding="utf-8")
    prepare_offscreen_check(["--check-offscreen"])


def test_offscreen_recovery_reopen_and_wav_transfers(tmp_path):
    import sys

    from scripts.check_rc import check_workflow
    from scripts.prepare_audio_check import seed_library

    seed_library(tmp_path, False)
    check_workflow(tmp_path, [sys.executable, "-B", str(ROOT / "soundexplorer.py")], include_long=False)


def test_verification_kit_rejects_changed_executable(tmp_path):
    import pytest

    from scripts.prepare_audio_check import prepare

    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "SoundExplorer.exe").write_bytes(b"changed")
    (tmp_path / "SHA256SUMS.txt").write_text("0" * 64 + r"  staging\SoundExplorer.exe", encoding="ascii")
    with pytest.raises(ValueError, match="manifest"):
        prepare(tmp_path, False)
    assert not list(tmp_path.glob("audio-check-*"))


def test_verification_kit_requires_exact_runtime(tmp_path, monkeypatch):
    import pytest

    from scripts import prepare_audio_check as kit
    from scripts.check_frozen import REQUIRED_FILES, WORKER

    directory = tmp_path / "dist"
    runtime = directory / "_internal"
    for name in ("SoundExplorer.exe", "SoundExplorer.MCP.exe", "integrations/reaper/SoundExplorer_Bridge.lua"):
        item = directory / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"component")
    with pytest.raises(ValueError, match="runtime directory"):
        list(kit.components(directory))
    for name in REQUIRED_FILES - {WORKER}:
        item = runtime / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"runtime")
    with pytest.raises(ValueError, match="missing runtime"):
        list(kit.components(directory))
    worker = runtime / WORKER
    worker.write_bytes(b"worker")
    manifest = tmp_path / "SHA256SUMS.txt"
    manifest.write_text("\n".join(f"{kit.digest(item)}  {name}" for item, name in kit.components(directory)), "ascii")
    monkeypatch.setattr(kit, "seed_library", lambda *_: None)
    root = kit.prepare(tmp_path, False)
    assert (root / "dist" / "_internal" / WORKER).read_bytes() == b"worker"
    worker.write_bytes(b"modified")
    with pytest.raises(ValueError, match="manifest"):
        kit.prepare(tmp_path, False)
    worker.write_bytes(b"worker")
    (runtime / "unknown.dll").write_bytes(b"extra")
    with pytest.raises(ValueError, match="manifest"):
        kit.prepare(tmp_path, False)
