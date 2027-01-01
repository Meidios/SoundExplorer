from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """Resolved application paths. Only ``resource`` and ``install`` are read-only."""

    resource: Path
    install: Path
    config: Path
    data: Path
    cache: Path
    logs: Path
    transfer: Path
    legacy: Path

    @classmethod
    def discover(cls, legacy_dir: str | Path | None = None) -> "RuntimePaths":
        frozen = bool(getattr(sys, "frozen", False))
        install = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parents[2]
        resource = Path(getattr(sys, "_MEIPASS", install)).resolve()
        legacy_override = os.environ.get("SOUNDEXPLORER_LEGACY_HOME")
        legacy = Path(legacy_override).expanduser().resolve() if legacy_override else (Path(legacy_dir).resolve() if legacy_dir else install)

        override = os.environ.get("SOUNDEXPLORER_DATA_HOME")
        if override:
            base = Path(override).expanduser().resolve()
        else:
            local_app_data = os.environ.get("LOCALAPPDATA")
            if not local_app_data:
                local_app_data = str(Path.home() / "AppData" / "Local")
            base = Path(local_app_data) / "SoundExplorer"

        documents = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents"
        transfer_override = os.environ.get("SOUNDEXPLORER_TRANSFER_HOME")
        transfer = Path(transfer_override).expanduser().resolve() if transfer_override else documents / "SoundExplorer" / "Transfer"
        return cls(
            resource=resource,
            install=install,
            config=base / "config",
            data=base / "data",
            cache=base / "cache",
            logs=base / "logs",
            transfer=transfer,
            legacy=legacy,
        )

    def ensure_writable_directories(self) -> None:
        for directory in (self.config, self.data, self.cache, self.logs, self.transfer):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def config_file(self) -> Path:
        return self.config / "soundexplorer_config.json"

    @property
    def layout_file(self) -> Path:
        return self.config / "soundexplorer_layouts.json"

    @property
    def migration_marker(self) -> Path:
        return self.config / "migration_v1.json"
