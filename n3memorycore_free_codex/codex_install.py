"""Register exactly the two Free Codex commands in a user's hook registry."""

import base64
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from uuid import uuid4

from . import paths, state

EVENTS = {"UserPromptSubmit": "--prompt", "Stop": "--stop"}
MODULE = "n3memorycore_free_codex.codex_entry"
_MODULE_COMMAND = re.compile(r"(?<!\S)-m\s+(?:n3memorycore_free_codex|n3memorycore)\.codex_entry(?=\s|$)")


def hook_path():
    override = os.environ.get("N3MC_CODEX_HOOKS_PATH")
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return (Path(override) if override else codex_home / "hooks.json").expanduser().resolve()


def handler_command(flag):
    python, short = str(Path(sys.executable).absolute()), f"-I -m {MODULE} {flag}"
    if os.name != "nt":
        return f"{shlex.quote(python)} {short}"
    if re.fullmatch(r"[\w:\\/.-]+", python):
        return f"{python} {short}"
    command = f"& '{python.replace(chr(39), chr(39) * 2)}' {short}; exit $LASTEXITCODE"
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"


def _is_ours(handler, flag):
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    encoded = re.search(r"(?i)\s-EncodedCommand\s+([A-Za-z0-9+/=]+)\s*$", command)
    if encoded:
        try:
            command = base64.b64decode(encoded[1], validate=True).decode("utf-16le")
        except (UnicodeError, ValueError):
            return False
    if _MODULE_COMMAND.search(command) and re.search(rf"(?<!\S){flag}(?=\s|$)", command):
        return True
    launcher = "n3mc-free-codex-hook.exe" if flag == "--prompt" else "n3mc-free-codex-stop-hook.exe"
    import ntpath
    direct = re.fullmatch(r"""\s*(?:"([^"]+)"|'([^']+)'|([^\s"';&|]+))\s*""", command)
    return bool(direct and ntpath.basename(next(value for value in direct.groups() if value)).casefold() == launcher)


def _replace_hooks(document):
    if not isinstance(document, dict):
        raise ValueError("hooks.json must contain a JSON object")
    events = document.setdefault("hooks", {})
    if not isinstance(events, dict):
        raise ValueError("hooks must contain a JSON object")
    for event, flag in EVENTS.items():
        groups = events.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"invalid {event} hook groups")
        replacement = {"type": "command", "command": handler_command(flag), "timeout": 120,
                       "statusMessage": "N3MC-Free-Codex memory"}
        output, added = [], False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"invalid {event} hook group")
            handlers = []
            for handler in group["hooks"]:
                if not _is_ours(handler, flag):
                    handlers.append(handler)
                elif not added and not group.get("matcher"):
                    handlers.append(dict(handler, **replacement))
                    added = True
            if handlers or not group["hooks"] or set(group) - {"hooks", "matcher"}:
                output.append(dict(group, hooks=handlers))
        if not added:
            output.append({"hooks": [replacement]})
        events[event] = output


def register_hooks():
    try:
        subprocess.run([*paths.python_cmd(isolated=True), "-c", f"import {MODULE}"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError) as error:
        raise OSError("Isolated Python cannot import the hook. Reinstall in a virtual environment "
                      "or writable system site-packages directory.") from error
    target = hook_path()
    with state.lock(target.with_name(target.name + ".n3mc.lock"), timeout=5, stale=60):
        previous = target.read_bytes() if target.exists() else None
        document = json.loads(previous.decode("utf-8-sig")) if previous is not None else {}
        original = json.loads(previous.decode("utf-8-sig")) if previous is not None else None
        _replace_hooks(document)
        if document == original:
            return target, False
        output = state.json_bytes(document)
        if previous is not None:
            backup = target.with_name(f"{target.name}.{uuid4().hex}.bak")
            state.atomic_write(backup, previous)
        state.atomic_write(target, output)
    return target, True
