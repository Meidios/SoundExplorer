# -*- mode: python ; coding: utf-8 -*-

import hashlib
import os
from pathlib import Path

version_file = os.environ.get("SOUNDEXPLORER_VERSION_FILE")
excluded = ["matplotlib", "pandas", "torch", "tensorflow", "mypy", "pytest", "setuptools"]
ui_assets = [
    ("icon.ico", "."),
    ("src/soundexplorer_ui/chevron-down.svg", "soundexplorer_ui"),
    ("src/soundexplorer_ui/chevron-up.svg", "soundexplorer_ui"),
    ("src/soundexplorer_ui/signal-check.svg", "soundexplorer_ui"),
    ("src/soundexplorer_ui/signal-cut.svg", "soundexplorer_ui"),
    ("src/soundexplorer_ui/signal-emblem.svg", "soundexplorer_ui"),
    ("src/soundexplorer_ui/fonts", "soundexplorer_ui/fonts"),
]


def _is_foreign_icu(entry):
    name = os.path.basename(entry[0]).lower()
    return name.startswith(("icudt", "icuin", "icuuc")) and name.endswith(".dll")


worker = Analysis(
    ["src/soundexplorer_ui/update_progress.py"],
    pathex=["src"],
    datas=ui_assets.copy(),
    excludes=excluded + ["numpy", "scipy", "sounddevice", "soundfile", "mcp", "pydantic"],
    optimize=1,
)
worker_exe = EXE(
    PYZ(worker.pure),
    worker.scripts,
    [entry for entry in worker.binaries if not _is_foreign_icu(entry)],
    worker.datas,
    name="SoundExplorer.Update",
    console=False,
    upx=False,
    icon=["icon.ico"],
    version=os.environ.get("SOUNDEXPLORER_UPDATE_VERSION_FILE"),
)
with open(worker_exe.name, "rb") as stream:
    worker_digest = hashlib.file_digest(stream, "sha256").hexdigest()
identity_hook = Path(workpath) / "soundexplorer_worker_identity.py"
identity_hook.write_text(f"import sys\nsys._soundexplorer_update_sha256 = {worker_digest!r}\n", encoding="utf-8")

a = Analysis(
    ["soundexplorer.py"],
    pathex=["src"],
    binaries=[],
    datas=ui_assets + [
        ("src/soundexplorer_services/ucs_categories.csv", "soundexplorer_services"),
        ("src/soundexplorer_ui/LICENSE-lucide.txt", "soundexplorer_ui"),
    ],
    # SciPy imports its vendored FFT namespace dynamically.
    hiddenimports=[
        "soundexplorer_core",
        "soundexplorer_ui.create",
        "soundexplorer_ui.layers",
        "scipy._external.array_api_compat.numpy.fft",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(identity_hook)],
    excludes=excluded,
    noarchive=False,
    optimize=1,
)

# Qt 6.10 uses the Windows ICU compatibility DLL (icuuc.dll).  A developer
# PATH can contain an unrelated ICU build with the same filename but versioned
# exports (for example Poppler's ICU).  PyInstaller would otherwise collect it
# and mask the compatible Windows DLL on every target machine.
a.binaries = [entry for entry in a.binaries if not _is_foreign_icu(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    contents_directory="_internal",
    name="SoundExplorer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="x86_64",
    icon=["icon.ico"],
    version=version_file,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    [("SoundExplorer.Update.exe", worker_exe.name, "DATA")],
    name="SoundExplorer",
    upx=False,
)
