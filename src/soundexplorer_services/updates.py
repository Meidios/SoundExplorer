"""Signed Meidios.Update.v1 checks and downloads, independent of the media workspace."""

import hashlib
import http.client
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from soundexplorer_core import __version__

from .update_policy import COS, GITHUB, PUBLIC_POINT

PRODUCT = {"product": "soundexplorer", "platform": "windows-x64", "channel": "stable"}
SOURCES = ("COS", "GitHub")
MAX_MANIFEST = 65536
MAX_INSTALLER = 256 * 1024 * 1024
CACHED_INSTALLER = "SoundExplorer-Setup.exe"
_VERSION = r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}"


class UpdateError(ValueError):
    """Safe display text. Transport errors can contain private redirect parameters."""


class _HttpError(OSError):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


def _source_error(source, error, resource):
    if isinstance(error, _HttpError):
        reason = {
            403: "Access denied",
            404: f"{resource} not found",
            429: "Too many requests. Try again later",
        }.get(error.status, "Update service unavailable")
        return f"{source}: {reason} (HTTP {error.status})."
    if isinstance(error, TimeoutError):
        return f"{source}: Request timed out."
    return f"{source}: Could not complete the transfer."


@dataclass(frozen=True)
class Release:
    version: str
    file: str
    size: int
    sha256: str
    changelog: tuple[str, ...]
    manifest: bytes = field(default=b"", repr=False, compare=False)

    def phase(self, running=__version__):
        target, installed = version_number(self.version), version_number(running)
        return "current" if target == installed else "available" if target > installed else "obsolete"


def version_number(value):
    if not isinstance(value, str) or not re.fullmatch(_VERSION, value):
        raise UpdateError("Invalid version.")
    return tuple(map(int, value.split(".")))


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def verify_manifest(raw: bytes) -> Release:
    invalid = "Invalid or unsigned SoundExplorer update."
    if not 0 < len(raw) <= MAX_MANIFEST:
        raise UpdateError(invalid)
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or canonical(data) + b"\n" != raw:
            raise UpdateError(invalid)
        signature = data.pop("signature")
        version = data["version"]
        changelog = data.get("changelog", [])
        if (
            not data.keys() <= {*PRODUCT, "version", "file", "size", "sha256", "changelog"}
            or any(data[k] != v for k, v in PRODUCT.items())
            or version_number(version)[0] != 3
            or data["file"] != f"SoundExplorer-{version}-Setup.exe"
            or type(data["size"]) is not int
            or not 0 < data["size"] <= MAX_INSTALLER
            or not re.fullmatch("[a-f0-9]{64}", data["sha256"])
            or not re.fullmatch("[a-f0-9]{128}", signature)
            or not isinstance(changelog, list)
            or len(changelog) > 64
            or not all(isinstance(line, str) and len(line.encode()) <= 4096 for line in changelog)
        ):
            raise UpdateError(invalid)
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), PUBLIC_POINT)
        der = utils.encode_dss_signature(int(signature[:64], 16), int(signature[64:], 16))
        key.verify(der, b"Meidios.Update.v1\0" + canonical(data), ec.ECDSA(hashes.SHA256()))
        return Release(version, data["file"], data["size"], data["sha256"], tuple(changelog), raw)
    except (InvalidSignature, KeyError, ValueError, TypeError, RecursionError) as exc:
        raise UpdateError(invalid) from exc


def _redirect(url, location):
    # GitHub redirects /latest/download/... through a tag to its temporary asset origin.
    # COS never redirects. Neither manifest can choose a host or download path.
    if url == GITHUB + "latest/download/latest.json" and re.fullmatch(
        re.escape(GITHUB) + r"download/v" + _VERSION + r"/latest\.json", location
    ):
        return location
    if url.startswith(GITHUB + "download/") and location.startswith(
        "https://release-assets.githubusercontent.com/github-production-release-asset/"
    ):
        return location
    raise UpdateError("Unexpected update redirect.")


def _fetch(url, limit, consume):
    deadline = time.monotonic() + (15 if limit == MAX_MANIFEST else 180)
    for _ in range(3):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname:
            raise UpdateError("Invalid update URL.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection = http.client.HTTPSConnection(parts.hostname, timeout=min(12, remaining))
        try:
            path = parts.path + ("?" + parts.query if parts.query else "")
            connection.request(
                "GET", path, headers={"User-Agent": "SoundExplorer-Updater", "Cache-Control": "no-cache"}
            )
            with connection.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = _redirect(url, response.getheader("Location", ""))
                    continue
                if response.status != 200:
                    raise _HttpError(response.status)
                length = response.getheader("Content-Length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > limit):
                    raise UpdateError("Unexpected update size.")
                total = 0
                while block := response.read1(min(256 * 1024, limit + 1 - total)):
                    total += len(block)
                    if time.monotonic() > deadline:
                        raise TimeoutError
                    if total > limit:
                        raise UpdateError("Oversized update.")
                    consume(block)
                if not total or (length is not None and total != int(length)):
                    raise OSError("Incomplete update.")
                return
        finally:
            connection.close()
    raise UpdateError("Too many update redirects.")


def check_source(source: str) -> Release:
    endpoint = {"COS": COS + "latest.json", "GitHub": GITHUB + "latest/download/latest.json"}[source]
    raw = bytearray()
    _fetch(endpoint, MAX_MANIFEST, raw.extend)
    return verify_manifest(bytes(raw))


def check():
    found = {}
    errors = []
    for source in SOURCES:
        try:
            found[source] = check_source(source)
        except (OSError, http.client.HTTPException) as exc:
            errors.append(_source_error(source, exc, "Update manifest"))
    if not found:
        raise UpdateError(" ".join(errors))
    latest = max(found.values(), key=lambda r: version_number(r.version))
    if any(r.version == latest.version and r != latest for r in found.values()):
        raise UpdateError("The two sources disagree on this release.")
    return latest, tuple(s for s, r in found.items() if r == latest)


def verify_download(release: Release, source: str, write=None):
    endpoint = {
        "COS": f"{COS}releases/{release.version}/{release.file}",
        "GitHub": f"{GITHUB}download/v{release.version}/{release.file}",
    }[source]
    digest = hashlib.sha256()
    size = 0

    def receive(block):
        nonlocal size
        size += len(block)
        if size > release.size:
            raise UpdateError("Oversized update.")
        digest.update(block)
        if write is not None:
            write(block)

    _fetch(endpoint, release.size, receive)
    if size != release.size or digest.hexdigest() != release.sha256:
        raise UpdateError("The installer does not match the signed release.")


class Cancelled(UpdateError):
    pass


def confirmed_release(release):
    if verify_manifest(release.manifest) != release or release.phase() != "available":
        raise UpdateError("This update is no longer applicable. Check for updates again.")


def check_file(stream, release, cancelled):
    digest = hashlib.sha256()
    if os.fstat(stream.fileno()).st_size != release.size:
        return False
    remaining = release.size
    while remaining:
        if cancelled():
            raise Cancelled
        block = stream.read(min(remaining, 512 * 1024))
        if not block:
            return False
        digest.update(block)
        remaining -= len(block)
    return not stream.read(1) and digest.hexdigest() == release.sha256


def prepare_installer(release, sources, directory, downloads, progress, cancelled):
    """Work only in our own cache. Never execute or replace a file in Downloads."""
    confirmed_release(release)
    directory.mkdir(parents=True, exist_ok=True)
    # One bounded cache slot for all releases. The manifest still pins the remote filename.
    target = directory / CACHED_INSTALLER
    progress("Checking saved installer…", None)
    try:
        with target.open("rb") as current:
            if check_file(current, release, cancelled):
                return target
    except OSError:
        pass

    def finish(output):
        if cancelled():
            raise Cancelled
        progress("Verifying installer…", None)
        output.seek(0)
        if not check_file(output, release, cancelled):
            return False
        output.close()
        if os.name == "nt":
            Path(output.name + ":Zone.Identifier").write_bytes(b"[ZoneTransfer]\r\nZoneId=3\r\n")
        os.replace(output.name, target)
        return True

    if downloads:
        previous = Path(downloads) / release.file
        try:
            if previous.is_file() and previous.stat().st_size == release.size:
                with previous.open("rb") as saved, NamedTemporaryFile(
                    dir=directory, suffix=".part", delete_on_close=False
                ) as output:
                    remaining = release.size
                    while remaining:
                        if cancelled():
                            raise Cancelled
                        block = saved.read(min(remaining, 512 * 1024))
                        if not block:
                            break
                        output.write(block)
                        remaining -= len(block)
                    if not remaining and finish(output):
                        return target
        except OSError:
            pass  # Downloads is optional, and may be offline or locked.

    errors = []
    for source in sources:
        if cancelled():
            raise Cancelled
        with NamedTemporaryFile(dir=directory, suffix=".part", delete_on_close=False) as output:
            label = f"Downloading from {source}…"
            progress(label, 0)
            last = 0

            def write(block):
                nonlocal last
                if cancelled():
                    raise Cancelled
                output.write(block)
                now = time.monotonic()
                if now - last >= 0.1 or output.tell() == release.size:
                    last = now
                    progress(label, output.tell())

            try:
                verify_download(release, source, write)
            except (OSError, http.client.HTTPException) as exc:
                errors.append(_source_error(source, exc, "Installer"))
                continue
            if not finish(output):
                raise UpdateError("The saved installer failed verification. Please retry.")
            return target
    raise UpdateError(" ".join(errors) or "Download failed. Check for updates again.")


def save_update(release: Release, sources: tuple[str, ...], folder: Path) -> Path:
    if release.phase() != "available":
        raise UpdateError("Only newer versions can be saved.")
    target = folder / release.file
    if target.exists():
        raise UpdateError("An installer with this name already exists in Downloads.")
    for source in sources:
        with NamedTemporaryFile(dir=folder, suffix=".part", delete_on_close=False) as output:
            try:
                verify_download(release, source, output.write)
            except (OSError, http.client.HTTPException):
                continue
            output.close()
            if os.name == "nt":
                Path(output.name + ":Zone.Identifier").write_bytes(b"[ZoneTransfer]\r\nZoneId=3\r\n")
                os.rename(output.name, target)  # Windows refuses to replace an existing file.
            else:
                os.link(output.name, target)
            return target
    raise UpdateError("Download failed. Check your connection and free disk space.")
