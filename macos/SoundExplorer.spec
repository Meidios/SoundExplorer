# Native PyInstaller bundle. Executed from the project root.
from pathlib import Path
import platform
import tomllib

version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
assets = [(str(p), "soundexplorer_ui") for p in Path("src/soundexplorer_ui").glob("*.svg")]
assets.extend([
    ("icon.ico", "."),
    ("src/soundexplorer_ui/fonts", "soundexplorer_ui/fonts"),
    ("src/soundexplorer_ui/LICENSE-lucide.txt", "soundexplorer_ui"),
    ("src/soundexplorer_services/ucs_categories.csv", "soundexplorer_services"),
    ("LICENSE", "licenses"),
    ("THIRD_PARTY_LICENSES.txt", "licenses"),
    ("THIRD_PARTY_NOTICES.md", "licenses"),
])
a = Analysis(
    [str(Path("soundexplorer.py").resolve())], pathex=[str(Path("src").resolve())],
    datas=[(str(Path(path).resolve()), dst) for path, dst in assets],
    runtime_hooks=[str(Path("macos/runtime.py").resolve())],
    hiddenimports=["soundexplorer_mcp.server", "soundexplorer_ui.create", "soundexplorer_ui.layers",
                   "scipy._external.array_api_compat.numpy.fft"],
    excludes=["matplotlib", "pandas", "torch", "tensorflow", "mypy", "pytest", "setuptools"],
    optimize=1,
)
exe = EXE(PYZ(a.pure), a.scripts, [], name="SoundExplorer", exclude_binaries=True,
          console=True, upx=False, target_arch=platform.machine())
payload = COLLECT(exe, a.binaries, a.datas, name="SoundExplorer", upx=False)
app = BUNDLE(payload, name="SoundExplorer.app", icon=str(Path("build/AppIcon.icns").resolve()),
             bundle_identifier="io.github.meidios.SoundExplorer", version=version,
             info_plist={"CFBundleShortVersionString": version, "CFBundleVersion": version,
                         "NSHighResolutionCapable": True, "LSApplicationCategoryType": "public.app-category.music",
                         "NSHumanReadableCopyright": "MEI (Meidios) and SoundExplorer contributors. GPL-3.0-only."})
