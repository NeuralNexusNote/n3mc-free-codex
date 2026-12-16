"""Prompts that Codex's app writes itself, which are not the person's messages.

Codex's app sends some requests through the UserPromptSubmit hook that the person never typed: the suggestion of
the next message (it starts with APP_PROMPT_PREFIX) and the consolidation of Codex's own memories (it runs in a
memory folder of Codex's home). Codex's events carry no field that marks them. The hook saves neither the request
nor the reply of that turn, writes nothing to the audit log and shows no notice.
"""

import hashlib
import json
import os
import time
from pathlib import Path

APP_PROMPT_PREFIX = "This is an app-generated request"
# Codex consolidates its own memories in these folders of its home (one per memory version).
MEMORY_DIRS = ("memories", "memories_v2")
MARKER_PREFIX = "app_"
MARKER_LIFETIME_SECONDS = 30 * 86400


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _same_form(path):
    r"""The path as os.path.normcase(os.path.abspath(...)) gives it, with Windows' extended-length prefix taken
    away (\\?\C:\... and \\.\C:\... are C:\...; \\?\UNC\server\share is \\server\share)."""
    if os.name == "nt":
        p = path.replace("/", "\\")
        if p[:8].upper() == "\\\\?\\UNC\\":
            path = "\\\\" + p[8:]
        elif p[:4] in ("\\\\?\\", "\\\\.\\") and len(p) > 6 and p[5] == ":":
            path = p[4:]
    return os.path.normcase(os.path.abspath(path))


def in_memory_folder(cwd):
    """True when cwd is one of Codex's memory folders or a folder under one. The rest of Codex's home (the home
    itself, the worktrees Codex makes for the person's work) is not; neither is a folder whose name only starts
    the same way."""
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    try:
        here = _same_form(cwd)
        home = _same_form(codex_home())
    except (OSError, ValueError):
        return False
    for name in MEMORY_DIRS:
        folder = os.path.join(home, os.path.normcase(name))
        if here == folder or here.startswith(folder.rstrip(os.sep) + os.sep):
            return True
    return False


def app_generated(text, cwd):
    """True for a prompt Codex's app wrote: it starts (after leading white space) with APP_PROMPT_PREFIX, or its
    cwd is in a memory folder of Codex's home. A message that only quotes the sentence later is not one."""
    if isinstance(text, str) and text.lstrip().startswith(APP_PROMPT_PREFIX):
        return True
    return in_memory_folder(cwd)


def _marker(directory, session, turn):
    digest = hashlib.sha256(json.dumps([session, turn], ensure_ascii=True).encode("ascii")).hexdigest()
    return Path(directory) / (MARKER_PREFIX + digest)


def mark(directory, session, turn):
    """Remember that this turn's prompt was app-generated, so that its Stop is skipped too, also when Codex sends the
    Stop again. Markers older than MARKER_LIFETIME_SECONDS are removed. Returns False when the marker could not be
    written."""
    try:
        Path(directory).mkdir(parents=True, exist_ok=True)
        _marker(directory, session, turn).touch()
    except OSError:
        return False
    expires = time.time() - MARKER_LIFETIME_SECONDS
    try:
        for path in Path(directory).glob(MARKER_PREFIX + "*"):
            try:
                if path.stat().st_mtime < expires:
                    path.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return True


def is_marked(directory, session, turn):
    """True when the turn's prompt was app-generated. The marker stays, so a repeated Stop is skipped as well. A
    marker that cannot be read counts as present: the reply is not saved."""
    try:
        _marker(directory, session, turn).stat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def stop_is_app_generated(directory, session, turn, cwd):
    """True for the Stop of an app-generated turn (its prompt was marked, or it ran in a memory folder)."""
    return in_memory_folder(cwd) or is_marked(directory, session, turn)
