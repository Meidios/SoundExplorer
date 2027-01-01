"""Shared, local-only wire format. No GUI or server dependencies at import time."""

import hashlib

from soundexplorer_core.runtime import RuntimePaths

MAX_REQUEST = 128 * 1024
MAX_REPLY = 4 * 1024 * 1024


def pipe_name():
    root = str(RuntimePaths.discover().config).casefold().encode()
    return "SoundExplorer-v1-" + hashlib.sha256(root).hexdigest()[:20]
