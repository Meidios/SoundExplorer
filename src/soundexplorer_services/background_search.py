"""One private request channel per MCP client. Never opens a desktop or a writable library."""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

from soundexplorer_core.clips import RequestError
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import read_object
from soundexplorer_core.storage import catalog_path
from soundexplorer_mcp import BACKGROUND_TOOLS, IDLE_SECONDS, MAX_REPLY, MAX_REQUEST, agent_switches
from soundexplorer_mcp.schema import TOOLS

from .automation import Session
from .search import connect


def _version(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def snapshot(paths):
    stamp = _version(paths.config_file)
    cfg = read_object(paths.config_file)
    if not all(agent_switches(cfg)):
        raise RequestError("Background search disabled. Check Settings > Integrations.")
    enabled = cfg.get("mcp_libraries", [])
    if not isinstance(enabled, list) or not all(isinstance(x, str) for x in enabled):
        raise RequestError("Check authorized libraries in Settings > Integrations.")
    root = Path(cfg.get("db_dir", "").strip() or paths.data)
    if not root.is_absolute():
        raise RequestError("Library directory unavailable.")
    with closing(connect(root / "meta.db", Event())) as db:
        allowed = {}
        versions = []
        for name, filename in db.execute("SELECT name, db_file FROM libraries ORDER BY name"):
            if name not in enabled:
                continue
            path = Path(catalog_path(str(root), filename))
            if not path.is_file() or path.resolve().parent != root.resolve():
                continue
            allowed[name] = str(path)
            versions.append((name, str(path), _version(path)[:2]))
    if stamp != _version(paths.config_file):
        raise RequestError("Access changed. Repeat the search.")
    return (stamp, tuple(versions)), cfg, allowed, root / "collections.db"


class Worker:
    def __init__(self):
        self.paths = RuntimePaths.discover()
        self.session = Session()
        self.version = None

    def reset(self):
        self.session.cancel.set()
        self.session = Session()
        self.version = None

    def call(self, name, args):
        if name not in BACKGROUND_TOOLS:
            raise RequestError("Desktop required. Open SoundExplorer and reconnect.")
        p = TOOLS[name][0].model_validate(args)
        version, cfg, libs, shared = snapshot(self.paths)
        if version != self.version:
            self.reset()
            self.version = version
        public = dict(
            enabled=True, backend="background", idle_timeout_sec=IDLE_SECONDS,
            permissions=dict.fromkeys(("workspace", "collections", "playback", "audio", "handoff", "reaper", "render"), False),
        )
        ctx = dict(public=public, settings=cfg, libraries=libs, shared=shared)
        if name == "get_library_permissions":
            public["libraries"] = [dict(name=key, authorized=True) for key in libs]
        if name == "list_libraries":
            ctx["collections"] = []
            if libs and shared.is_file():
                with closing(connect(shared, self.session.cancel)) as db:
                    ctx["collections"] = [dict(id=k, name=v) for k, v in db.execute("SELECT id,name FROM collections ORDER BY name")]
        if name == "get_context":
            public["selected_count"] = 0
        if name not in ("get_library_permissions", "get_context", "list_libraries") and not libs:
            raise RequestError("No authorized library.")
        if name in ("inspect_sounds", "find_similar"):
            ids = p.asset_ids if name == "inspect_sounds" else [p.asset_id]
            assets = [self.session.asset(k) for k in ids]
            current = self.session.indexed_rows([(a.database, a.path) for a in assets])
            if any(current[a.database, a.path] != a.row for a in assets):
                raise RequestError("Asset changed. Repeat the search.")
        result = self.session.run(name, p, ctx)
        if snapshot(self.paths)[0] != version:
            self.reset()
            raise RequestError("Access changed. Repeat the search.")
        return result

    def reply(self, message):
        try:
            request = json.loads(message)
            result = self.call(request["tool"], request["args"])
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            if len(encoded) <= MAX_REPLY:
                return encoded
            error = "Response too large. Lower the result limit."
        except RequestError as exc:
            error = str(exc)
        except KeyError:
            error = "Unknown or expired handle or unauthorized library. Repeat the search."
        except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, RecursionError):
            self.reset()
            error = "Check the request and library access."
        except Exception:
            self.reset()
            error = "Background search unavailable. Reconnect."
        return json.dumps(dict(error=error)).encode()


def run_worker(channel, *, idle=IDLE_SECONDS):
    worker = Worker()
    try:
        with channel, ThreadPoolExecutor(max_workers=1) as pool:
            while channel.poll(idle):
                message = channel.recv_bytes(MAX_REQUEST)
                task = pool.submit(worker.reply, message)
                try:
                    # The stdio bridge serializes requests. An early read means
                    # the caller disconnected. Cancel inference before shutdown.
                    while not task.done():
                        if channel.poll(.1):
                            return
                        version = worker.version
                        if version is not None and version[0] != _version(worker.paths.config_file):
                            worker.session.cancel.set()
                    channel.send_bytes(task.result())
                finally:
                    if not task.done():
                        worker.session.cancel.set()
    except (EOFError, OSError):
        pass
    finally:
        worker.reset()


def main(handle):
    if os.name == "nt":
        from multiprocessing.connection import PipeConnection as Connection
    else:
        from multiprocessing.connection import Connection
    try:
        run_worker(Connection(int(handle)))
    except (ValueError, OSError):
        return 1
    return 0
