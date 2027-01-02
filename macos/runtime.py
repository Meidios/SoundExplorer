"""Set macOS application paths and route the bundled stdio command."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Finder and clients that filter TMPDIR must find the same local Qt socket.
# Use the OS-provided per-user directory, never a shared /tmp fallback.
user_tmp = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip())
if not user_tmp.is_absolute() or not user_tmp.is_dir() or user_tmp.stat().st_uid != os.getuid():
    raise RuntimeError("No macOS per-user temporary directory")
os.environ["TMPDIR"] = str(user_tmp)
tempfile.tempdir = str(user_tmp)

home = Path.home() / "Library" / "Application Support" / "SoundExplorer"
os.environ.setdefault("SOUNDEXPLORER_DATA_HOME", str(home))
os.environ.setdefault("SOUNDEXPLORER_TRANSFER_HOME", str(home / "Transfer"))
if sys.argv[1:2] == ["--mac-stdio"]:
    del sys.argv[1]
    from soundexplorer_mcp.server import main

    sys.exit(main())
