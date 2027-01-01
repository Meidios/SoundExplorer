# SoundExplorer · Third-party notices / 第三方许可声明

SoundExplorer's original code is licensed under the GNU General Public License,
**version 3 only** (`GPL-3.0-only`). See [LICENSE](LICENSE). There is no
warranty, to the extent permitted by law. Upstream materials retain their own
copyrights and terms. No commercial Qt subscription or right to redistribute
third-party audio is granted here.

SoundExplorer 原创代码以 GNU GPL 第 3 版授权，不含自动采用后续版本的选项。
第三方代码、字体、图标和数据沿用各自的条款。该授权不改变用户素材的权属。

The [offline license collection](THIRD_PARTY_LICENSES.txt) contains upstream
notices, including dependency versions and source locations. It covers the
Windows build environment as well as the GUI and MCP programs. Inclusion in
the collection does not mean that every tool or optional component is shipped.
For a versioned download, see `SOURCE.txt` in the installation or source ZIP.

## Interface and data

| Component | Attribution and terms |
| --- | --- |
| [Lucide](https://lucide.dev/) | Lucide contributors, ISC; Feather portions by Cole Bemis, MIT. See `src/soundexplorer_ui/LICENSE-lucide.txt`. |
| [Inter](https://github.com/rsms/inter) and [Noto Sans SC](https://github.com/notofonts/noto-cjk) | SIL Open Font License 1.1. See `Inter-OFL.txt` and `Noto-OFL.txt` under `src/soundexplorer_ui/fonts/`. |
| [Industrial GRID and SIGNAL](https://github.com/yasneg616/marathon-like-deepseek-harness-skin/tree/e996e1e74a204ca898394c5a9958d9c32d7d87d2/assets/fonts) | Where included: yasneg616, MIT. See `Industrial-MIT.txt` in the same directory. |
| ZipMerge label renderer | MEI (Meidios), MIT. See `ZipMerge-MIT.txt` in the same directory. |
| [Universal Category System](https://universalcategorysystem.com/) | The 8.2.1 category names, CatIDs and translations come from the public domain initiative by Tim Nielsen, Justin Drury, Kai Paquin and the UCS community. See [UCS resources](https://resources.universalcategorysystem.com/). |

## Audio, GUI and runtime

| Component | Terms and source |
| --- | --- |
| [Mutagen 1.47.0](https://pypi.org/project/mutagen/1.47.0/#files) | GPL-2.0-or-later; the GPLv3 option is used for this combination. The upstream GPLv2 text is retained. |
| [Qt 6.10.2](https://download.qt.io/archive/qt/6.10/6.10.2/single/) and [PySide6 / Shiboken 6.10.2](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.10.2-src/) | The Qt Company and contributors. GPLv3 for this distribution where applicable. The upstream options vary by module. See [Qt third-party code](https://doc.qt.io/qt-6.10/licenses-used-in-qt.html), [Qt PDF](https://doc.qt.io/qt-6.10/qtpdf-licensing.html) and [Qt for Python notices](https://doc.qt.io/qtforpython-6/licenses.html). |
| Software OpenGL (`opengl32sw.dll`) | [Mesa 11.2.2](https://archive.mesa3d.org/older-versions/11.x/11.2.2/) and [LLVM 3.6.2](https://github.com/llvm/llvm-project/tree/llvmorg-3.6.2/llvm), MIT-style and University of Illinois/NCSA terms. |
| [SoundDevice](https://github.com/spatialaudio/python-sounddevice) and [PortAudio 19.7.0](https://github.com/PortAudio/portaudio/tree/v19.7.0) | MIT-style terms for the wrapper and PortAudio. [DLL build inputs](https://github.com/spatialaudio/portaudio-binaries/tree/bf2681cd2c6c88c2ad83341049b2420d805d5353). ASIO is a trademark and technology of Steinberg Media Technologies GmbH. The ASIO-enabled DLL also uses the [Steinberg SDK](https://www.steinberg.net/asiosdk); the upstream build does not pin an SDK revision. |
| [SoundFile](https://github.com/bastibe/python-soundfile/tree/0.13.1) and [libsndfile 1.2.2](https://github.com/libsndfile/libsndfile/tree/1.2.2) | BSD-3-Clause for SoundFile; LGPL-2.1-or-later for libsndfile by Erik de Castro Lopo and contributors. [Windows build recipe](https://github.com/bastibe/libsndfile-binaries/tree/a3e6f9769d0c7e91d2d036cf0fdbe5b4bbf18b87). Includes [FLAC 1.4.3](https://github.com/xiph/flac/tree/1.4.3), [Ogg](https://github.com/xiph/ogg), [Vorbis 1.3.7](https://github.com/xiph/vorbis/tree/v1.3.7), [Opus 1.5.2](https://github.com/xiph/opus/tree/v1.5.2) (Xiph.Org and contributors, BSD-style), [LAME 3.100](https://sourceforge.net/projects/lame/files/lame/3.100/) and [libmpg123](https://www.mpg123.de/download.shtml) (LGPL, respective project contributors). |
| [Python-SoXR](https://github.com/dofuuz/python-soxr) and [libsoxr](https://sourceforge.net/projects/soxr/files/) | LGPL-2.1-or-later; see also the bundled PFFFT notice. |
| [NumPy](https://numpy.org/), [SciPy](https://scipy.org/) | BSD and bundled component terms, including OpenBLAS and compiler runtime notices in the wheel licenses. |
| [CPython 3.13.14](https://www.python.org/downloads/release/python-31314/), [SQLite](https://sqlite.org/copyright.html), [OpenSSL](https://openssl-library.org/source/), [libffi](https://github.com/libffi/libffi) | PSF license and incorporated notices; SQLite is public domain, OpenSSL 3 uses Apache-2.0, libffi uses MIT-style terms. |
| [PyInstaller](https://pyinstaller.org/) and [Inno Setup](https://jrsoftware.org/isinfo.php) | PyInstaller GPL-2.0-or-later with its bootloader exception. Inno Setup by Jordan Russell and Martijn Laan, under its own license. Microsoft Visual C++ runtime files remain subject to Microsoft's redistribution terms. |

## Source and rebuilding

Use the release's `SoundExplorer-<version>-Source.zip`, not a moving branch.
`uv.lock` records versions, URLs and hashes, including Python source archives
where published. The offline collection also identifies the locked MCP SDK,
network and validation libraries, transitive dependencies and build tools.
Native packages without a PyPI source archive have separate upstream sources;
for Windows extensions see [pywin32](https://github.com/mhammond/pywin32).
Use `uv sync --locked --dev` to prepare the environment. To test a compatible
replacement library, install its rebuilt wheel into the project environment
and run `.venv\Scripts\python.exe soundexplorer.py` or rebuild with
`.\scripts\build_release.ps1 -VerifyOnly`. Do not re-sync over the replacement.
