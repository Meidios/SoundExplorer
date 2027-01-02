"""Runtime-path scoped settings and backwards-compatible workspace snapshots."""

import logging
import math
from pathlib import Path

from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import error_code, read_object, recovery_advice, write_object
from soundexplorer_mcp import agent_switches

CONFIG_VERSION = 4
DEFAULT_FONT_FAMILY = "Inter"
DEFAULT_FONT_SIZE = 14


def authorized_libraries(settings, dbmgr):
    values = settings.get("mcp_libraries")
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        return {}
    allowed = set(values)
    return {name: path for name, path in zip(dbmgr.list_libs(), dbmgr.library_paths()) if name in allowed}


def _default_config():
    return {
        "config_version": CONFIG_VERSION,
        "language": "en",
        "audio_device": None,
        "audio_device_descriptor": {},
        "audio_system": "",
        "audio_buffer_size": 512,
        "audio_sample_rate": 48000,
        "audio_bit_depth": 0,
        "audio_ds_format": "float32",
        "audio_ds_buffers": 4,
        "audio_asio_driver": "",
        "font_family": DEFAULT_FONT_FAMILY,
        "font_size": DEFAULT_FONT_SIZE,
        "theme": "graphite",
        "show_lib_bar": True,
        "accent_color": "#a8ddfd",
        "auto_play": True,
        "volume_percent": 100,
        "match_enabled": False,
        "auto_check_updates": True,
        "highlight_matches": True,
        "highlight_text": True,
        "highlight_background": True,
        "match_target": -20.0,
        "include_lfe": False,
        "mcp_enabled": True,
        "mcp_background": True,
        "mcp_matching": True,
        "mcp_libraries": [],
        "mcp_workspace": True,
        "mcp_collections": False,
        "mcp_playback": True,
        "mcp_audio": False,
        "mcp_handoff": False,
        "mcp_reaper": False,
        "mcp_render": False,
        "db_dir": "",
        "cache_dir": "",
        "transfer_dir": "",
        "last_library": "",
        "show_info_panel": True,
        "show_progress_bar": False,
        "reduce_motion": False,
        "enable_gpu_analysis": True,
        "enable_spectral_colors": True,
        "enable_region_detection": True,
        "region_auto": True,
        "region_threshold_db": -80.0,
        "region_min_gap_ms": 100,
        "region_min_dur_ms": 50,
        "region_mode": "silence",
        "take_pre_ms": 0,
        "take_post_ms": 0,
        "take_sync": "onset",
        "take_manual_ms": 0,
    }


class Preferences:
    def __init__(self, paths: RuntimePaths):
        self.paths = paths
        self.config_error = ""
        self.layout_error = False

    @staticmethod
    def _read(path: Path):
        try:
            return read_object(path)
        except FileNotFoundError:
            return {}

    def load_config(self):
        try:
            saved = self._read(self.paths.config_file)
            if saved.get("language") not in ("en", "zh_CN"):
                saved.pop("language", None)
            for key in ("db_dir", "cache_dir", "transfer_dir", "font_family", "theme",
                        "accent_color", "graphite_accent_color", "signal_accent_color"):
                if key in saved and not isinstance(saved[key], str):
                    raise ValueError("Invalid setting")
            for key in ("font_size", "audio_buffer_size", "region_min_gap_ms", "region_min_dur_ms"):
                if key in saved and (type(saved[key]) is not int or not 0 <= saved[key] <= 2**31 - 1):
                    raise ValueError("Invalid numeric setting")
            target = saved.get("match_target", -20.0)
            if not isinstance(target, (int, float)) or not -60 <= target <= -6:
                saved.pop("match_target", None)
            for key in (
                "include_lfe", "match_enabled", "auto_check_updates", "highlight_matches",
                "highlight_text", "highlight_background", "enable_gpu_analysis", "region_auto",
            ):
                if type(saved.get(key, False)) is not bool:
                    saved.pop(key, None)
            volume = saved.get("volume_percent", 100)
            if type(volume) is not int or not 0 <= volume <= 100:
                saved.pop("volume_percent", None)
            threshold = saved.get("region_threshold_db", -80.0)
            for key in ("take_pre_ms", "take_post_ms", "take_manual_ms"):
                value = saved.get(key, 0)
                if type(value) is not int or not (-5000 if key == "take_manual_ms" else 0) <= value <= 5000:
                    saved.pop(key, None)
            if saved.get("take_sync") not in ("start", "onset", "peak", "rms_peak", "manual"):
                saved.pop("take_sync", None)
            if not isinstance(threshold, (float, int)) or not math.isfinite(threshold):
                raise ValueError("Invalid region threshold")
            if not isinstance(saved.get("audio_device_descriptor") or {}, dict):
                raise ValueError("Invalid audio device")
            tabs = saved.get("locked_tabs", [])
            if not isinstance(tabs, list) or not all(isinstance(t, dict) for t in tabs):
                raise ValueError("Invalid saved tabs")
            for tab in tabs:
                if any(
                    not isinstance(tab.get(k, ""), str) for k in ("label", "lib_name", "folder_filter", "search_text")
                ):
                    raise ValueError("Invalid saved tab text")
                selected = tab.get("selected_paths", [])
                if not isinstance(selected, list) or not all(isinstance(item, str) for item in selected):
                    raise ValueError("Invalid saved selection")
            self.config_error = ""
            if "show_glow_effect" in saved and "reduce_motion" not in saved:
                saved["reduce_motion"] = not saved["show_glow_effect"]
            saved["mcp_enabled"], saved["mcp_background"] = agent_switches(saved)
            # Upgrade only the old default pair. A later explicit selection of
            # Segoe UI at 13 px must survive the next launch.
            if saved.get("config_version", 1) in (1, 2):
                if saved.get("font_family") == "Segoe UI" and saved.get("font_size") == 13:
                    saved.pop("font_family")
                    saved.pop("font_size")
            if saved.get("config_version", 1) in (1, 2, 3):
                saved["config_version"] = CONFIG_VERSION
            return _default_config() | saved
        except (OSError, ValueError, OverflowError, RecursionError) as error:
            logging.error("Cannot load settings (%s)", error_code(error))
            self.config_error = recovery_advice(error)
            return _default_config() | {"mcp_enabled": False, "mcp_background": False}

    def apply_release_appearance(self, settings, version):
        # Only the first GUI launch of this packaged release changes existing profiles.
        if version != "3.6.6" or settings.get("graphite_366_applied") is True:
            return
        settings.update(theme="graphite", font_family=DEFAULT_FONT_FAMILY, graphite_366_applied=True)
        if not self.save_config(settings):
            logging.warning("Could not persist first-launch appearance. Will retry on close.")

    def save_config(self, settings, *, cancelled=None):
        if self.config_error:
            return False
        cfg = dict(settings, config_version=CONFIG_VERSION)
        for obsolete in ("show_glow_effect", "audio_bit_depth", "audio_ds_format", "audio_ds_buffers"):
            cfg.pop(obsolete, None)
        try:
            write_object(self.paths.config_file, cfg, cancelled=cancelled)
        except (OSError, ValueError, TypeError) as error:
            logging.error("Cannot save settings (%s)", error_code(error))
            return False
        return True

    def _layouts(self):
        data = self._read(self.paths.layout_file)
        if "columns" in data and "slots" not in data:
            data = {"last_single": data}
        if not isinstance(data.setdefault("slots", {}), dict):
            raise ValueError("Invalid layout slots")
        if any(not isinstance(slot, dict) for slot in data["slots"].values() if slot is not None):
            raise ValueError("Invalid manual layout")
        return data

    def load_layout(self, slot=None):
        try:
            data = self._layouts()
        except (OSError, ValueError, RecursionError) as error:
            logging.error("Cannot load layout (%s)", error_code(error))
            self.layout_error = True
            return None
        if slot is None:
            self.layout_error = False
            # Older releases wrote their last session to F1, or a single flat object.
            return data.get("autosave") or data["slots"].get("0") or data.get("last_single")
        return data["slots"].get(str(slot))

    def save_layout(self, slot, layout, *, cancelled=None):
        if slot is None and self.layout_error:
            return False
        try:
            data = self._layouts()
            if slot is None:
                data["autosave"] = layout
            else:
                data["slots"][str(slot)] = layout
            write_object(self.paths.layout_file, data, cancelled=cancelled)
            return True
        except (OSError, ValueError, TypeError, RecursionError) as error:
            logging.error("Cannot save layout (%s)", error_code(error))
            return False

    def slot_names(self):
        try:
            return {
                int(k): v.get("name", "")
                for k, v in self._layouts()["slots"].items()
                if k.isdigit() and isinstance(v, dict)
            }
        except (OSError, ValueError, RecursionError):
            return {}
