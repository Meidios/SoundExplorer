"""Archived Meidios.UpdateProbe.v1 console application using the desktop verifier."""

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from soundexplorer_core import __version__
from soundexplorer_services import updates


def probe(args):
    report = dict(updates.PRODUCT, protocol="Meidios.UpdateProbe.v1", running=__version__)
    if args == ["--meidios-update-probe-info"]:
        return report
    if args != ["--meidios-update-probe"]:
        raise ValueError("Invalid probe mode")
    release = updates.check_source("COS")
    phase = release.phase()
    if phase == "obsolete":
        raise ValueError("Obsolete release")
    if phase == "available":
        updates.verify_download(release, "COS")
    return dict(
        report,
        version=release.version,
        file=release.file,
        size=release.size,
        sha256=release.sha256,
        phase=phase,
        downloaded=phase == "available",
    )


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(updates.canonical(probe(sys.argv[1:])) + b"\n")
    except Exception:
        sys.exit("Update verification failed")
