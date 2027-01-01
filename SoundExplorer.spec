# -*- mode: python ; coding: utf-8 -*-

import os

version_file = os.environ.get("SOUNDEXPLORER_VERSION_FILE")

a = Analysis(
    ["soundexplorer.py"],
    pathex=["src"],
    binaries=[],
    datas=[
        ("icon.ico", "."),
        ("src/soundexplorer_services/ucs_categories.csv", "soundexplorer_services"),
        ("src/soundexplorer_ui/LICENSE-lucide.txt", "soundexplorer_ui"),
        ("src/soundexplorer_ui/chevron-down.svg", "soundexplorer_ui"),
        ("src/soundexplorer_ui/chevron-up.svg", "soundexplorer_ui"),
        ("src/soundexplorer_ui/signal-check.svg", "soundexplorer_ui"),
        ("src/soundexplorer_ui/signal-cut.svg", "soundexplorer_ui"),
        ("src/soundexplorer_ui/signal-emblem.svg", "soundexplorer_ui"),
        ("src/soundexplorer_ui/fonts", "soundexplorer_ui/fonts"),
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
    runtime_hooks=[],
    excludes=["matplotlib", "pandas", "torch", "tensorflow"],
    noarchive=False,
    optimize=1,
)

# Qt 6.10 uses the Windows ICU compatibility DLL (icuuc.dll).  A developer
# PATH can contain an unrelated ICU build with the same filename but versioned
# exports (for example Poppler's ICU).  PyInstaller would otherwise collect it
# and mask the compatible Windows DLL on every target machine.
_foreign_icu_names = {
    "icudt.dll",
    "icuin.dll",
    "icuuc.dll",
}


def _is_foreign_icu(entry):
    name = os.path.basename(entry[0]).lower()
    return name in _foreign_icu_names or (
        name.startswith(("icudt", "icuin", "icuuc")) and name.endswith(".dll")
    )


a.binaries = [entry for entry in a.binaries if not _is_foreign_icu(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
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
