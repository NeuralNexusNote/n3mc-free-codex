"""Resolve the installation's data paths and Python child process command."""

import os
from pathlib import Path
import sys

HOME_DIR = Path(os.environ.get("N3MC_FREE_CODEX_HOME") or Path.home() / ".n3mc-free-codex").expanduser().resolve()
MEMORY_DIR = HOME_DIR / ".memory"
CONFIG_FILE = HOME_DIR / "config.json"
DB_PATH = MEMORY_DIR / "n3memory.db"
PID_FILE = MEMORY_DIR / "n3mc.pid"
AUDIT_LOG = MEMORY_DIR / "audit.log"
NOTICES_FILE = MEMORY_DIR / "notices.json"
SERVER_LOG = MEMORY_DIR / "server.log"
SERVER_START_FAILED = MEMORY_DIR / "server_start_failed"


def python_cmd(*, isolated=False):
    if isolated or sys.flags.isolated:
        return [sys.executable] + ["-I"]
    if sys.version_info >= (3, 11) and Path.cwd() != Path(__file__).resolve().parent.parent:
        return [sys.executable] + ["-P"]
    return [sys.executable]


def utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="")
