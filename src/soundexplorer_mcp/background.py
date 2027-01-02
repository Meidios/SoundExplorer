"""Start a private search worker only when the desktop endpoint is absent."""

import json
import os
import subprocess
import sys
import time
from multiprocessing import Pipe
from pathlib import Path

from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import read_object

from . import BACKGROUND_TOOLS, IDLE_SECONDS, MAX_REPLY, agent_switches


def enabled():
    try:
        settings = read_object(RuntimePaths.discover().config_file)
        return all(agent_switches(settings))
    except (OSError, ValueError, RecursionError):
        return False


class Background:
    def __init__(self):
        self.process = None
        self.channel = None
        self.last_reply = None

    def running(self):
        return (self.process is not None and self.process.poll() is None
                and self.last_reply is not None and time.monotonic() - self.last_reply < IDLE_SECONDS)

    def start(self):
        if getattr(sys, "frozen", False):
            argv = [str(Path(sys.executable).with_name("SoundExplorer.exe"))]
        else:
            argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().parents[2] / "soundexplorer.py")]
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        self.channel, child = Pipe()
        with child:
            handle = child.fileno()
            args = {}
            if os.name == "nt":
                os.set_handle_inheritable(handle, True)
                info = subprocess.STARTUPINFO()
                info.lpAttributeList = {"handle_list": [handle]}
                args.update(startupinfo=info, creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                args.update(pass_fds=(handle,))
            self.process = subprocess.Popen(
                [*argv, "--mcp-read-worker", str(handle)], env=env, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **args,
            )

    def request(self, name, message):
        if name not in BACKGROUND_TOOLS:
            return dict(error="Desktop required. Open SoundExplorer and reconnect.")
        if not enabled():
            self.close()
            return dict(error="SoundExplorer unavailable. Enable agent connections and background search in Settings > Integrations.")
        if not self.running():
            self.close()
            self.start()
        try:
            self.channel.send_bytes(message)
            if not self.channel.poll(180):
                raise TimeoutError
            reply = json.loads(self.channel.recv_bytes(MAX_REPLY))
            self.last_reply = time.monotonic()
            return reply
        except (EOFError, OSError):
            self.close()
            raise ConnectionError from None

    def close(self):
        self.last_reply = None
        if self.channel:
            self.channel.close()
            self.channel = None
        if self.process:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=3)
            self.process = None
