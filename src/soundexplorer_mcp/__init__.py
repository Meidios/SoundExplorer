"""Shared, local-only wire format. No GUI or server dependencies at import time."""

import hashlib

from soundexplorer_core.runtime import RuntimePaths

IDLE_SECONDS = 90
BACKGROUND_TOOLS = frozenset({
    "get_library_permissions", "get_context", "list_libraries", "search_sounds",
    "inspect_sounds", "find_similar", "register_reference_wav", "find_similar_reference", "search_loop_slices",
})

MAX_WAV = 8 * 1024 * 1024
MAX_REQUEST = 12 * 1024 * 1024  # One base64 encoded WAV plus the JSON envelope.
MAX_REPLY = 4 * 1024 * 1024


def agent_switches(saved):
    """Resolve the same connection defaults in the GUI, stdio bridge and worker."""
    # Older versions persisted the disabled defaults even for untouched profiles.
    # Never reopen a disabled connection with existing grants. v4 saves are explicit.
    legacy_defaults = (
        saved.get("config_version") in (1, 2, 3)
        and saved.get("mcp_libraries") == []
        and saved.get("mcp_enabled") is False
        and saved.get("mcp_background", False) is False
        and saved.get("mcp_workspace", True) is True
        and saved.get("mcp_playback", True) is True
        and all(saved.get("mcp_" + key, False) is False
                for key in ("collections", "audio", "handoff", "reaper", "render"))
    )
    if legacy_defaults:
        return True, True
    return saved.get("mcp_enabled", True) is True, saved.get("mcp_background", True) is True


def pipe_name():
    root = str(RuntimePaths.discover().config).casefold().encode()
    return "SoundExplorer-v1-" + hashlib.sha256(root).hexdigest()[:20]
