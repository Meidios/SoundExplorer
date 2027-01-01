"""Refresh the offline Windows license collection after reviewing dependency changes."""

import argparse
import hashlib
import html
import importlib.metadata
import io
import re
import sys
import tarfile
import tomllib
import urllib.request
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COLLECTION = "THIRD_PARTY_LICENSES.txt"
QT_PACKAGES = {"pyside6", "pyside6-addons", "pyside6-essentials", "shiboken6"}
UPSTREAM = {
    "feathericons/feather/v4.29.2/LICENSE": "308028e93fcf84972523cdf6e616f73168546b4953895f516d01287f16fe7bee",
    "llvm/llvm-project/llvmorg-3.6.2/llvm/LICENSE.TXT": "e3bc36440fc927c62d5cc24efeefe225a14d4e34ffeb0c92e430625cce9ee444",
    "qt/qtbase/v6.10.2/LICENSES/LGPL-3.0-only.txt": "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
    "PortAudio/portaudio/v19.7.0/LICENSE.txt": "ec52a1952d701f94e5135719a47376da4ee0b4a0201f1cafb49f61db6480ac3d",
    "xiph/flac/1.4.3/COPYING.Xiph": "12600ea1a7affcbf469bd0d8b2cd725e4167114a2ee834b88f5d2857bfd7ddbf",
    "xiph/ogg/v1.3.5/COPYING": "d2ab5758336489da61c12cc5bb757da5339c4ae9001f9bb0562b4370249af814",
    "xiph/vorbis/v1.3.7/COPYING": "ec1815db59fcd302846df949d7424876cb2e2dc5ed1606c5fb0b36787b1cf43a",
    "xiph/opus/v1.5.2/COPYING": "01e1167d54a096d123cf6dfbbeb19587278845c6481d2d66d545669846079551",
    "openssl/openssl/openssl-3.0.21/LICENSE.txt": "7d5450cb2d142651b8afa315b5f238efc805dad827d91ba367d8516bc9d49e7a",
    "spdx/license-list-data/v3.26.0/text/MPL-2.0.txt": "66a3107d5ad6a058aab753eaac2047ccb2ed0e39465dd0fe5844da3e300d5172",
}
QT_DOCS = {
    "qtcore": "d0cbcd1dad2ce02b1ed07041f61c75e7cfc7b6d81fa7dcf1537d57a48d5ca0af",
    "qtgui": "a466bc1abe77445c9278941733cc3fb02abdfab4b2fdf49403ae4c6fba7a61b5",
    "qtimageformats": "5cbf6929804b25752553c18b6603f8ecf779bd94f1968ad6dcf9439f11826a18",
    "qtnetwork": "f1afe7cd9c3153c90ca91001e3d66967fc9d76a0991f90dcae92d2870b6565d7",
    "qtqml": "6afcdc56241780f9e6aaccd1f399ec3c11f9f2d5b3b6c310728a1752787e88cb",
    "qtquick": "aa3498280419662b442ef03c7247d8132f7187ecbc83efe1b7e3ff5b7e80fdf3",
    "qtquickcontrols": "219faed37b27f8f0bcbad4eda9352ff2f8802c2f6dfde3154aa7a73cc5abaf29",
    "qtsvg": "79a0f40873cab03840ac56bfa091c2703cd67cb7722750da791df85833ab4a8a",
    "qtvirtualkeyboard": "aed0cbf3c4c8ea18ea7df2b5b98f51630456e4f05aecbf34875cb735e996e289",
}
PDF_COMPONENTS = (
    "abseil", "fast-float", "freetype", "harfbuzz-ng", "icu", "libjpeg-turbo", "libpng",
    "pdfium", "the-chromium-project", "zlib",
)


def download(url: str, expected: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as response:
        content = response.read()
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError(f"Upstream notice changed: {url}")
    return content


def license_blocks(page: bytes) -> str:
    blocks = re.findall(r"<pre\b[^>]*>(.*?)</pre>", page.decode(), re.DOTALL)
    if not blocks:
        raise ValueError("Missing license text in attribution page")
    return "\n\n".join(html.unescape(html.unescape(block)).strip() for block in blocks)


def native_notices() -> Iterator[tuple[str, bytes]]:
    mesa = "https://archive.mesa3d.org/older-versions/11.x/11.2.2/mesa-11.2.2.tar.xz"
    data = download(mesa, "40e148812388ec7c6d7b6657d5a16e2e8dabba8b97ddfceea5197947647bdfb4")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as archive:
        yield mesa, license_blocks(archive.extractfile("mesa-11.2.2/docs/license.html").read()).encode()

    base = "https://download.qt.io/online/qtsdkrepository/all_os/qt/qt6_6102_unix_line_endings_src/qt.qt6.6102.doc"
    for module, digest in QT_DOCS.items():
        suffix = f".{module}" if module in {"qtimageformats", "qtvirtualkeyboard"} else ""
        url = f"{base}{suffix}/6.10.2-0-202601261212{module}-documentation.tar.xz"
        with tarfile.open(fileobj=io.BytesIO(download(url, digest)), mode="r|xz") as archive:
            for member in archive:
                if not member.name.startswith(f"{module}/{module}-attribution-") or not member.name.endswith(".html"):
                    continue
                if module == "qtquick" and not member.name.endswith("-yoga.html"):
                    continue
                text = license_blocks(archive.extractfile(member).read())
                yield f"Qt 6.10.2: {member.name}", text.encode()

    pdf = {}
    for component in PDF_COMPONENTS:
        url = f"https://doc.qt.io/qt-6.10/qtpdf-3rdparty-{component}.html"
        with urllib.request.urlopen(url, timeout=30) as response:
            pdf[url] = license_blocks(response.read()).encode()
    if hashlib.sha256(b"\n".join(pdf.values())).hexdigest() != "8a31f442fc501f351f6ce48daf97df69df0bc39469f094befb415474b38c471d":
        raise ValueError("Review updated Qt PDF notices")
    yield from pdf.items()


def packages(root: Path) -> dict[str, str]:
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    return {
        entry["name"]: entry["version"]
        for entry in lock["package"]
        if entry["name"] not in {"soundexplorer", "macholib"}
    }


def collect(inno: Path) -> str:
    sections = ["SoundExplorer | Windows dependencies and build tools | upstream notices"]

    def append(label: str, data: bytes) -> None:
        text = data.decode("utf-8-sig")
        if not text.strip():
            raise ValueError(f"Empty license: {label}")
        sections.append(f"===== {label} =====\n" + "\n".join(line.rstrip() for line in text.splitlines()).rstrip())

    append(f"CPython {sys.version.split()[0]}", (Path(sys.base_prefix) / "LICENSE.txt").read_bytes())
    append("Inno Setup", (inno / "license.txt").read_bytes())
    for name, version in packages(ROOT).items():
        dist = importlib.metadata.distribution(name)
        if dist.version != version:
            raise ValueError(f"Run uv sync --locked --dev first: {name} != {version}")
        sections.append(f"Package: {name}=={version}\nhttps://pypi.org/project/{name}/{version}/#files")
        if name in QT_PACKAGES:
            if version != "6.10.2":
                raise ValueError("Review the Qt notices for this version")
            sections.append("The Qt Company and contributors. GPL-3.0-only option: see LICENSE and THIRD_PARTY_NOTICES.md.")
            continue
        notices = [
            path for path in dist.files or ()
            if re.match(r"^(?:[^/]+\.dist-info/|setuptools/_vendor/|scipy/)", str(path))
            and path.name.lower().startswith(("license", "copying", "notice"))
            and path.suffix.lower() not in {".py", ".pyc", ".pyi"}
        ]
        if not notices:
            raise ValueError(f"Review missing upstream terms: {name}")
        for path in sorted(notices):
            append(str(path), path.locate().read_bytes())
    for name, relative in (("soundfile", "_soundfile_data/COPYING"),
                           ("sounddevice", "_sounddevice_data/portaudio-binaries/README.md")):
        append(relative, importlib.metadata.distribution(name).locate_file(relative).read_bytes())
    for asset in sorted((ROOT / "src/soundexplorer_ui").rglob("*.txt")):
        if asset.name == "LICENSE-lucide.txt" or asset.name.endswith(("-MIT.txt", "-OFL.txt")):
            append(asset.relative_to(ROOT).as_posix(), asset.read_bytes())
    for path, expected in UPSTREAM.items():
        url = f"https://raw.githubusercontent.com/{path}"
        append(url, download(url, expected))
    for label, data in native_notices():
        append(label, data)
    return "\n\n".join(sections) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inno", type=Path, required=True, help="Inno Setup installation directory")
    args = parser.parse_args()
    (ROOT / COLLECTION).write_text(collect(args.inno), encoding="utf-8", newline="\n")
