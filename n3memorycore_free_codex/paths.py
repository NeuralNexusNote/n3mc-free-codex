"""Resolve the data folder (~/.n3mc-free-codex or $N3MC_FREE_CODEX_HOME) and the paths derived from it.

The code lives in this package; the personal data lives outside the repository.
"""
import os


def _resolve_home_dir() -> str:
    env = os.environ.get("N3MC_FREE_CODEX_HOME")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(os.path.expanduser("~"), ".n3mc-free-codex")


HOME_DIR = _resolve_home_dir()
MEMORY_DIR = os.path.join(HOME_DIR, ".memory")
CONFIG_FILE = os.path.join(HOME_DIR, "config.json")
CONFIG_LOCK = os.path.join(MEMORY_DIR, "config.lock")
DB_PATH = os.path.join(MEMORY_DIR, "n3memory.db")
PID_FILE = os.path.join(MEMORY_DIR, "n3mc.pid")
AUDIT_LOG = os.path.join(MEMORY_DIR, "audit.log")
SERVER_LOG = os.path.join(MEMORY_DIR, "server.log")
SERVER_START_FAILED = os.path.join(MEMORY_DIR, "server_start_failed")
NOTICES_FILE = os.path.join(MEMORY_DIR, "notices.json")
VEC_MODEL_FILE = os.path.join(MEMORY_DIR, "vec_model.txt")


def python_cmd(*, isolated=False):
    """The command that starts a child Python: [sys.executable], plus -P on Python 3.11 and later so
    that the child does not put the current folder on sys.path (see the safe-path block at the top of
    the entry modules). -P is left out when this package itself lives in the current folder (a source
    checkout run in place), because the child could then not find the package."""
    import sys
    cmd = [sys.executable]
    if isolated or sys.flags.isolated:
        return [*cmd, "-I"]
    try:
        cwd = os.path.normcase(os.path.abspath(os.getcwd()))
        pkg_parent = os.path.normcase(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if sys.version_info >= (3, 11) and pkg_parent != cwd:
            cmd.append("-P")
    except Exception:  # noqa: BLE001
        pass
    return cmd
