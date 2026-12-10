"""Resolve a connected save's project tag from the hook working directory."""

from pathlib import Path
import subprocess


def project_name(directory):
    if not isinstance(directory, str) or not directory or "\0" in directory:
        return None
    path = Path(directory)
    if not path.is_absolute():
        return None
    try:
        result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                encoding="utf-8", errors="replace", timeout=2, check=True)
        return Path(result.stdout.rstrip("\r\n")).name or path.name or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return path.name or None
