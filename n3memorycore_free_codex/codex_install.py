"""Install the two Codex handlers in the user's hook registry."""
import base64
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path

EVENT_FLAGS = {"UserPromptSubmit": "--prompt", "Stop": "--stop"}
MODULE = "n3memorycore_free_codex.codex_entry"
STATUS = "N3MC-Free-Codex memory"
_OWN_MODULE = re.compile(r"(?<![\w.])(?:n3memorycore_free_codex|n3memorycore)\.codex_entry(?![\w.])")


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
    path = hooks_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".n3mc.lock")
    deadline = time.monotonic() + 5
    while True:
        try:
            with lock.open("xb"):
                pass
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"another hooks registration holds {lock}")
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
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as handle:
            staging = Path(handle.name)
            handle.write((json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
        return path, True
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
        lock.unlink(missing_ok=True)
