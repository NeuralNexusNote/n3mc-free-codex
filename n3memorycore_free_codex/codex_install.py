"""Install the two Codex handlers in the user's hook registry."""
import base64
import json
import ntpath
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .paths import python_cmd

EVENT_FLAGS = {"UserPromptSubmit": "--prompt", "Stop": "--stop"}
MODULE = "n3memorycore_free_codex.codex_entry"
STATUS = "N3MC-Free-Codex memory"
_OWN_MODULE = re.compile(r"(?<![\w.])(?:n3memorycore_free_codex|n3memorycore)\.codex_entry(?![\w.])")
_OWN_LAUNCHERS = {"--prompt": "n3mc-free-codex-hook.exe", "--stop": "n3mc-free-codex-stop-hook.exe"}
LOCK_WAIT_SECONDS = 5
LOCK_MAX_AGE_SECONDS = 60


class HookImportError(OSError):
    pass


def hooks_path():
    override = os.environ.get("N3MC_CODEX_HOOKS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return (home / "hooks.json").expanduser().resolve()


def handler_command(flag, executable=None, *, windows=None):
    executable = str(executable or Path(sys.executable).absolute())
    windows = os.name == "nt" if windows is None else windows
    if not windows:
        return f"{shlex.quote(executable)} -I -m {MODULE} {flag}"
    if re.fullmatch(r"[\w.:\\/-]+", executable):
        return f"{executable} -I -m {MODULE} {flag}"
    quoted = executable.replace("'", "''")
    script = f"& '{quoted}' -I -m {MODULE} {flag}; exit $LASTEXITCODE"
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"


def _owns_handler(handler, flag):
    if not isinstance(handler, dict) or handler.get("type") != "command":
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    direct = re.fullmatch(r'\s*(?:"([^"]+)"|\x27([^\x27]+)\x27|([^\s"\x27;&|]+))\s*', command)
    if direct:
        executable = next(part for part in direct.groups() if part is not None)
        return ntpath.basename(executable).casefold() == _OWN_LAUNCHERS.get(flag)
    encoded = re.search(r"(?i)(?:^|\s)-EncodedCommand\s+([A-Za-z0-9+/=]+)\s*$", command)
    if encoded:
        try:
            command = base64.b64decode(encoded[1], validate=True).decode("utf-16le")
        except (ValueError, UnicodeError):
            return False
    return bool(re.search(r"(?<!\S)-m\s+", command) and _OWN_MODULE.search(command)
                and re.search(r"(?<![\w-])" + flag + r"(?![\w-])", command))


def _merge(document, commands):
    if not isinstance(document, dict):
        raise ValueError("hooks.json must contain a JSON object")
    hooks = document.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks.json 'hooks' must be a JSON object")
    for event, flag in EVENT_FLAGS.items():
        blocks = hooks.setdefault(event, [])
        if not isinstance(blocks, list):
            raise ValueError(f"hooks.json {event} must be a JSON array")
        new_handler = {"type": "command", "command": commands[flag],
                       "timeout": 120, "statusMessage": STATUS}
        merged = []
        added = False
        for block in blocks:
            if not isinstance(block, dict) or not isinstance(block.get("hooks"), list):
                raise ValueError(f"hooks.json {event} contains an invalid hook block")
            handlers = []
            for handler in block["hooks"]:
                if not _owns_handler(handler, flag):
                    handlers.append(handler)
                elif not added and not block.get("matcher"):
                    handlers.append({**handler, **new_handler})
                    added = True
            if handlers or not block["hooks"]:
                merged.append({**block, "hooks": handlers})
        if not added:
            merged.append({"hooks": [new_handler]})
        hooks[event] = merged


def register_hooks():
    try:
        result = subprocess.run(
            [*python_cmd(isolated=True), "-c", f"import {MODULE}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        reason = type(error).__name__
    else:
        reason = f"exit {result.returncode}" if result.returncode else None
    if reason:
        raise HookImportError(f"the isolated Python hook import failed ({reason}); "
                              "reinstall in a virtual environment or a writable system site-packages directory.")
    path = hooks_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".n3mc.lock")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            handle = lock.open("xb")
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_MAX_AGE_SECONDS:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            except PermissionError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"another hooks registration holds {lock}. "
                                   "If no registration is running, remove this lock file and retry.")
            time.sleep(0.05)
    staging = None
    try:
        raw = path.read_bytes() if path.exists() else None
        document = json.loads(raw.decode("utf-8-sig")) if raw is not None else {}
        before = json.dumps(document, ensure_ascii=False, sort_keys=True)
        _merge(document, {flag: handler_command(flag) for flag in EVENT_FLAGS.values()})
        if raw is not None and before == json.dumps(document, ensure_ascii=False, sort_keys=True):
            return path, False
        if raw is not None:
            backup = path.with_name(f"{path.name}.{time.time_ns()}.bak")
            with backup.open("xb") as stream:
                stream.write(raw)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as stream:
            staging = Path(stream.name)
            stream.write((json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
        return path, True
    finally:
        try:
            if staging is not None:
                staging.unlink(missing_ok=True)
        finally:
            lock_info = os.fstat(handle.fileno())
            handle.close()
            try:
                if os.path.samestat(lock_info, lock.stat()):
                    lock.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
