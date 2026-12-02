"""Project labels for connected Pro records."""
import os
import subprocess
from pathlib import Path


def project_name(cwd):
    if not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd:
        return None
    path = Path(cwd)
    try:
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        git = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=2, check=False, **options,
        )
        if git.returncode == 0 and git.stdout.strip():
            path = Path(git.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return path.name or None
