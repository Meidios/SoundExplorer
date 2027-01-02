"""Transport-independent checks using an ephemeral test signer."""

import hashlib
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from soundexplorer_services import updates


@pytest.fixture
def sign(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    monkeypatch.setattr(updates, "PUBLIC_POINT", point)

    def signed(version="3.0.1", **changes):
        data = dict(
            updates.PRODUCT,
            file=f"SoundExplorer-{version}-Setup.exe",
            version=version,
            size=3,
            sha256=hashlib.sha256(b"abc").hexdigest(),
        )
        data.update(changes)
        signature = key.sign(b"Meidios.Update.v1\0" + updates.canonical(data), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(signature)
        return updates.canonical(dict(data, signature=f"{r:064x}{s:064x}")) + b"\n"

    return signed


def test_numeric_version_and_signed_fields(sign):
    item = updates.verify_manifest(sign("3.0.10", changelog=["音效库"]))
    assert item.phase("3.0.9") == "available"
    assert item.phase("3.0.10") == "current"
    assert item.phase("3.1.0") == "obsolete"
    raw = sign()
    for data in (
        raw[:-1],
        raw + b"\n",
        raw.replace(b'"size":3', b'"size":2'),
        raw.replace(b'"size":3', b'"size":3,"size":3'),
        raw.replace(b"\n", b"\r\n"),
        sign(product="other"),
        sign(channel="test"),
        sign(platform="mac"),
        sign(file="../other.exe"),
        sign(size=True),
        sign(size=updates.MAX_INSTALLER + 1),
        sign("4.0.0"),
        sign("3.00.0"),
        sign(url="https://example.invalid"),
        sign(changelog=["a" * 4097]),
        b" " * 65537,
    ):
        with pytest.raises(updates.UpdateError):
            updates.verify_manifest(data)


def test_only_expected_github_redirects():
    latest = updates.GITHUB + "latest/download/latest.json"
    tag = updates.GITHUB + "download/v3.0.1/latest.json"
    asset = "https://release-assets.githubusercontent.com/github-production-release-asset/1/test"
    assert updates._redirect(latest, tag) == tag
    assert updates._redirect(tag, asset) == asset
    for src, dst in ((updates.COS, asset), (latest, asset), (asset, tag), (tag, asset.replace(".com/", ".com.evil/"))):
        with pytest.raises(updates.UpdateError):
            updates._redirect(src, dst)


@pytest.mark.parametrize("status,reason", [
    (403, "Access denied"), (404, "manifest not found"), (429, "Too many requests"), (503, "unavailable")
])
def test_update_reports_http_failures_without_transport_details(monkeypatch, status, reason):
    from unittest.mock import MagicMock

    connection = MagicMock()
    connection.getresponse.return_value.__enter__.return_value.status = status
    monkeypatch.setattr(updates.http.client, "HTTPSConnection", lambda *a, **kw: connection)
    with pytest.raises(updates.UpdateError) as error:
        updates.check()
    assert all(text in str(error.value) for text in (str(status), reason, "COS", "GitHub"))
    assert connection.request.call_count == 2


def test_stale_offline_conflicting_sources(sign, monkeypatch):
    newer = updates.verify_manifest(sign())
    old = updates.verify_manifest(sign("3.0.0"))
    other = updates.verify_manifest(sign(size=4))
    monkeypatch.setattr(updates, "check_source", {"COS": old, "GitHub": newer}.__getitem__)
    assert updates.check() == (newer, ("GitHub",))
    monkeypatch.setattr(updates, "check_source", {"COS": other, "GitHub": newer}.__getitem__)
    with pytest.raises(updates.UpdateError, match="disagree"):
        updates.check()

    def read(source):
        if source == "COS":
            raise TimeoutError
        return newer

    monkeypatch.setattr(updates, "check_source", read)
    assert updates.check() == (newer, ("GitHub",))


def test_byte_check_fallback_and_no_overwrite(sign, monkeypatch, tmp_path):
    major, minor, patch = updates.version_number(updates.__version__)
    version = f"{major}.{minor}.{patch + 1}"
    offer = updates.verify_manifest(sign(version))
    calls = []

    def read(url, limit, write):
        calls.append(url)
        assert limit == 3
        if url.startswith(updates.COS):
            write(b"a")
            raise TimeoutError
        write(b"abc")

    monkeypatch.setattr(updates, "_fetch", read)
    target = updates.save_update(offer, updates.SOURCES, tmp_path)
    assert target.read_bytes() == b"abc"
    assert calls == [
        f"{updates.COS}releases/{version}/{offer.file}",
        f"{updates.GITHUB}download/v{version}/{offer.file}",
    ]
    with pytest.raises(updates.UpdateError, match="already exists"):
        updates.save_update(offer, updates.SOURCES, tmp_path)
    assert list(tmp_path.iterdir()) == [target]
    next_offer = updates.verify_manifest(sign(f"{major}.{minor}.{patch + 2}"))
    for payload in (b"ab", b"abcd", b"xyz"):
        monkeypatch.setattr(updates, "_fetch", lambda url, limit, write: write(payload))
        with pytest.raises(updates.UpdateError):
            updates.save_update(next_offer, updates.SOURCES, tmp_path)
        assert list(tmp_path.iterdir()) == [target]


def test_user_initiated_check_shared_across_settings(monkeypatch, sign):
    from PySide6.QtWidgets import QApplication

    from soundexplorer_ui.update_check import UpdateCheck

    app = QApplication.instance() or QApplication([])
    calls = []
    item = updates.verify_manifest(sign(updates.__version__))
    monkeypatch.setattr(updates, "check", lambda: (calls.append(1) or item, updates.SOURCES))
    first = UpdateCheck()
    assert not calls
    first.button.click()
    first.button.click()
    second = UpdateCheck()
    assert not second.button.isEnabled()
    first.close()
    deadline = time.monotonic() + 5
    while second.session.busy and time.monotonic() < deadline:
        app.processEvents()
    assert second.button.isEnabled() and "COS and GitHub" in second.details.text() and calls == [1]
    second.close()


@pytest.fixture
def offer(sign):
    return updates.verify_manifest(sign("3.99.9", changelog=["New feature", "<b>Only plain text</b>"]))


def test_confirmed_update_reuses_only_verified_packages(monkeypatch, tmp_path, offer):
    cache = tmp_path / "cache"
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    user_copy = downloads / offer.file
    user_copy.write_bytes(b"old")
    calls = []
    progress = []

    def fetch(url, size, consume):
        calls.append(url)
        if url.startswith(updates.COS):
            consume(b"a")
            raise TimeoutError
        consume(b"abc")

    monkeypatch.setattr(updates, "_fetch", fetch)

    def run():
        return updates.prepare_installer(
            offer, updates.SOURCES, cache, downloads, lambda *args: progress.append(args), lambda: False
        )

    path = run()
    assert path.read_bytes() == b"abc" and user_copy.read_bytes() == b"old"
    assert len(calls) == 2 and ("Downloading from GitHub…", 3) in progress
    assert run() == path and len(calls) == 2
    path.write_bytes(b"xyz")
    user_copy.write_bytes(b"abc")
    assert run().read_bytes() == b"abc" and len(calls) == 2
    assert user_copy.exists() and list(cache.iterdir()) == [path]


def test_update_aborts_before_executing_untrusted_or_partial_bytes(monkeypatch, tmp_path, offer):
    from dataclasses import replace

    def run(release=offer, stop=lambda: False):
        return updates.prepare_installer(release, ("COS",), tmp_path, None, lambda *_: None, stop)

    for changed in (replace(offer, version="3.99.10"), replace(offer, manifest=b"{}"), replace(offer, file="other.exe")):
        with pytest.raises(updates.UpdateError):
            run(changed)
    for payload in (b"a", b"abc4", b"xyz"):
        monkeypatch.setattr(updates, "_fetch", lambda url, size, consume: consume(payload))
        with pytest.raises(updates.UpdateError):
            run()
    with pytest.raises(updates.Cancelled):
        run(stop=lambda: True)
    assert not list(tmp_path.iterdir())


def test_installer_restart_only_for_confirmed_version(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from soundexplorer_services import update_install as install

    target = tmp_path / "Audio tools" / "SoundExplorer.exe"
    package = tmp_path / "installer.exe"
    command = install.installer_command(package, target)
    assert command[0] == str(package) and f"/DIR={target.parent}" in command
    assert {"/NORESTART", "/VERYSILENT", "/NOCLOSEAPPLICATIONS", "/NORESTARTAPPLICATIONS"} <= set(command)
    run = MagicMock()
    start = MagicMock()
    monkeypatch.setattr(install.subprocess, "run", run)
    monkeypatch.setattr(install.subprocess, "Popen", start)
    monkeypatch.setattr(install, "installed_app", lambda version: tmp_path / "different.exe")
    for code in (1, 5, 8, 0):
        run.return_value.returncode = code
        with pytest.raises(updates.UpdateError):
            install.run_installer(package, target, "3.99.9")
        start.assert_not_called()
    monkeypatch.setattr(install, "installed_app", lambda version: target)
    install.run_installer(package, target, "3.99.9")
    assert start.call_args.args[0] == [str(target)]
    assert start.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    start.reset_mock()
    install.run_installer(package, target, "3.99.9", launch=False)
    start.assert_not_called()


def test_completed_update_cleans_owned_cache_but_keeps_downloads(tmp_path):
    from soundexplorer_services import update_install as install

    root = tmp_path / "Updates"
    root.mkdir()
    (root / updates.CACHED_INSTALLER).write_bytes(b"installer")
    (root / "latest.json").write_bytes(b"manifest")
    helper = root / install.WORKER
    helper.write_bytes(b"helper")
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    user_copy = downloads / updates.CACHED_INSTALLER
    user_copy.write_bytes(b"user copy")

    install.cleanup_update_cache(root)

    assert not (root / updates.CACHED_INSTALLER).exists()
    assert not (root / "latest.json").exists()
    assert helper.exists() and user_copy.read_bytes() == b"user copy"


@pytest.mark.parametrize("case", ["current", "previous", "newer", "invalid", "wrong-package", "orphan", "foreign"])
def test_startup_cleanup_is_scoped_to_completed_updates(tmp_path, monkeypatch, sign, case):
    from soundexplorer_services import update_install as install

    root = tmp_path / "Updates"
    root.mkdir()
    monkeypatch.setattr(install, "check_host", lambda: None)
    monkeypatch.setattr(install, "update_root", lambda: root)
    monkeypatch.setattr(install, "_retired_worker", lambda path: case != "foreign")
    setup = root / updates.CACHED_INSTALLER
    helper = root / install.WORKER
    manifest = root / "latest.json"
    unrelated = root / "keep.txt"
    helper.write_bytes(b"test copy")
    unrelated.write_bytes(b"user data")
    if case not in ("orphan", "foreign"):
        version = {"previous": "3.0.0", "newer": "3.99.9"}.get(case, updates.__version__)
        manifest.write_bytes(b"{}" if case == "invalid" else sign(version))
        setup.write_bytes(b"xyz" if case == "wrong-package" else b"abc")
    install.cleanup_previous_update()
    assert unrelated.read_bytes() == b"user data"
    assert helper.exists() == (case not in ("current", "previous", "orphan"))
    assert setup.exists() == manifest.exists() == (case in ("newer", "invalid", "wrong-package"))


def test_startup_cleanup_defers_occupied_or_locked_cache(tmp_path, monkeypatch, sign):
    from pathlib import Path

    from soundexplorer_services import update_install as install

    monkeypatch.setattr(install, "check_host", lambda: None)
    monkeypatch.setattr(install, "update_root", lambda: tmp_path)
    setup = tmp_path / updates.CACHED_INSTALLER
    manifest = tmp_path / "latest.json"
    manifest.write_bytes(sign(updates.__version__))
    setup.write_bytes(b"abc")
    with install.cache_access(tmp_path):
        install.cleanup_previous_update()
        assert setup.exists() and manifest.exists()
    unlink = Path.unlink

    def locked(path, *args, **kwargs):
        if path == setup:
            raise PermissionError
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        install.cleanup_previous_update()
    assert setup.exists() and manifest.exists()
    install.cleanup_previous_update()
    assert not setup.exists() and not manifest.exists()


def test_startup_cleanup_requires_installed_host(tmp_path, monkeypatch):
    from soundexplorer_services import update_install as install

    def uninstalled():
        raise updates.UpdateError("Not installed")

    monkeypatch.setattr(install, "check_host", uninstalled)
    monkeypatch.setattr(install, "update_root", lambda: pytest.fail("Must not open the update cache"))
    install.cleanup_previous_update()


@pytest.mark.parametrize("case", ["success", "version", "changed", "missing-hash", "cancel", "replaced"])
def test_directory_build_stages_verified_worker(tmp_path, monkeypatch, offer, case):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows handles")
    import _winapi
    from unittest.mock import MagicMock

    from soundexplorer_services import update_install as install

    application = tmp_path / "app" / "SoundExplorer.exe"
    source = application.parent / "_internal" / install.WORKER
    source.parent.mkdir(parents=True)
    source.write_bytes(b"changed" if case == "changed" else b"verified")
    cache = tmp_path / "cache"
    cache.mkdir()
    helper = cache / install.WORKER
    helper.write_bytes(b"previous")
    expected = hashlib.sha256(b"verified").hexdigest()
    monkeypatch.setattr(sys, "executable", str(application))
    if case != "missing-hash":
        monkeypatch.setattr(sys, "_soundexplorer_update_sha256", expected, raising=False)
    monkeypatch.setattr(install, "check_host", lambda: None)
    monkeypatch.setattr(install, "update_root", lambda: cache)
    version = MagicMock(return_value="3.0.0" if case == "version" else install.__version__)
    monkeypatch.setattr(install, "_app_version", version)
    launch = MagicMock()
    launch.return_value.poll.return_value = None
    monkeypatch.setattr(install.subprocess, "Popen", launch)
    monkeypatch.setattr(_winapi, "WaitForSingleObject", lambda *args: _winapi.WAIT_OBJECT_0)
    if case == "replaced":
        copy_worker = install._copy_worker

        def replace_after_copy(root, cancelled):
            result = copy_worker(root, cancelled)
            helper.write_bytes(b"replaced")
            return result

        monkeypatch.setattr(install, "_copy_worker", replace_after_copy)
    if case == "success":
        handoff = install.stage_helper(offer, {}, lambda: False)
        try:
            version.assert_called_once_with(source, (install.WORKER,))
            assert helper.read_bytes() == source.read_bytes()
            assert (cache / "latest.json").read_bytes() == offer.manifest
            command = launch.call_args.args[0]
            assert command[:5] == [str(helper), "--install-update", handoff.token, str(updates.os.getpid()), "0"]
            assert launch.call_args.kwargs["cwd"] == cache
            assert launch.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        finally:
            handoff.finish(False)
    else:
        with pytest.raises(updates.Cancelled if case == "cancel" else updates.UpdateError):
            install.stage_helper(offer, {}, lambda: case == "cancel")
        launch.assert_not_called()
        if case != "replaced":
            assert helper.read_bytes() == b"previous"
            assert not (cache / "latest.json").exists()
    assert not list(cache.glob("*.part"))


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("case", ["success", "helper-timeout", "host-timeout", "changed", "setup-error"])
def test_windows_update_commit_and_final_checks(tmp_path, monkeypatch, offer, case, legacy):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows handles")
    import _winapi
    from unittest.mock import MagicMock

    from soundexplorer_services import update_install as install

    helper = tmp_path / install.WORKER
    helper.write_bytes(b"test")
    setup = tmp_path / updates.CACHED_INSTALLER
    setup.write_bytes(b"abc")
    manifest = tmp_path / "latest.json"
    manifest.write_bytes(offer.manifest)
    app = tmp_path / "SoundExplorer.exe"
    monkeypatch.setattr(install, "update_root", lambda: tmp_path)
    monkeypatch.setattr(install, "installed_app", lambda version: app)
    monkeypatch.setattr(sys, "executable", str(helper))
    run, launch = MagicMock(), MagicMock()
    if case == "setup-error":
        run.side_effect = updates.UpdateError("Simulated install failure")
    monkeypatch.setattr(install, "run_installer", run)
    monkeypatch.setattr(install.subprocess, "Popen", launch)
    monkeypatch.setattr(install, "child_environment", lambda: {})
    waits = []

    def wait(handles, all_done, timeout):
        waits.append((len(handles), all_done, timeout))
        if all_done and case == "changed":
            manifest.write_bytes(b"{}")
        if case == ("host-timeout" if all_done else "helper-timeout"):
            return _winapi.WAIT_TIMEOUT
        return _winapi.WAIT_OBJECT_0

    monkeypatch.setattr(_winapi, "WaitForMultipleObjects", wait)
    handoff = install.Handoff()
    pid = updates.os.getpid()
    args = (handoff.token, pid, pid if legacy else "0", hashlib.sha256(offer.manifest).hexdigest(), lambda text: None)
    try:
        if case in ("changed", "host-timeout", "setup-error"):
            with pytest.raises(updates.UpdateError):
                install.apply_update(*args)
        else:
            install.apply_update(*args)
    finally:
        handoff.finish(False)
    assert install.HOST_TIMEOUT * 1000 < install.COMMIT_TIMEOUT_MS
    assert waits[0] == (4 if legacy else 3, False, install.COMMIT_TIMEOUT_MS)
    if case != "helper-timeout":
        assert waits[1] == (2 if legacy else 1, True, 120_000)
    if case in ("success", "setup-error"):
        run.assert_called_once_with(setup, app, offer.version, launch=False)
    else:
        run.assert_not_called()
    if case == "success":
        launch.assert_called_once_with([str(app)], cwd=app.parent, env={})
        assert not setup.exists() and not manifest.exists()
    else:
        launch.assert_not_called()
        assert setup.exists() and manifest.exists()


def test_windows_update_lock_and_cancel(tmp_path, monkeypatch, offer):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows handles")
    import _winapi
    import threading
    from unittest.mock import MagicMock

    from soundexplorer_services import update_install as install

    helper = tmp_path / install.WORKER
    helper.write_bytes(b"test")
    target = tmp_path / updates.CACHED_INSTALLER
    target.write_bytes(b"abc")
    (tmp_path / "latest.json").write_bytes(offer.manifest)
    monkeypatch.setattr(install, "update_root", lambda: tmp_path)
    monkeypatch.setattr(install, "installed_app", lambda v: tmp_path / "SoundExplorer.exe")
    monkeypatch.setattr(sys, "executable", str(helper))
    install_package = MagicMock()
    monkeypatch.setattr(install, "run_installer", install_package)
    handoff = install.Handoff()
    args = (handoff.token, updates.os.getpid(), updates.os.getpid(), hashlib.sha256(offer.manifest).hexdigest(), print)
    with pytest.raises(updates.UpdateError):
        install.apply_update(*args[:3], "0" * 64, print)
    worker = threading.Thread(target=install.apply_update, args=args, daemon=True)
    worker.start()
    try:
        assert _winapi.WaitForSingleObject(handoff.ready, 2000) == 0
        with pytest.raises(PermissionError):
            target.write_bytes(b"modified")
    finally:
        handoff.finish(False)
    worker.join(2)
    assert not worker.is_alive()
    install_package.assert_not_called()
    target.write_bytes(b"now unlocked")
