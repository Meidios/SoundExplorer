from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))



@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    """Set all roots before importing the app, including tests that only build widgets."""
    from soundexplorer_core.runtime import RuntimePaths

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh"))
    for key, leaf in (("DATA", "runtime"), ("TRANSFER", "transfer"), ("LEGACY", "legacy")):
        monkeypatch.setenv(f"SOUNDEXPLORER_{key}_HOME", str(tmp_path / leaf))
    ensure = RuntimePaths.ensure_writable_directories

    def checked(paths):
        for directory in (paths.config, paths.data, paths.cache, paths.logs, paths.transfer, paths.legacy):
            assert directory.resolve().is_relative_to(tmp_path.resolve()), directory
        ensure(paths)

    monkeypatch.setattr(RuntimePaths, "ensure_writable_directories", checked)
    yield
    # A test may close Integrations while the client profiles are still being read.
    if "soundexplorer_ui.settings" in sys.modules:
        from PySide6.QtCore import QThreadPool

        assert QThreadPool.globalInstance().waitForDone(5000)
