"""Receive one Codex hook event and save it under the host's conversation IDs."""
import os as _os
import sys as _sys

if __name__ == "__main__":
    # Keep current-folder imports only when running directly from the checkout.
    try:
        _cwd = _os.path.normcase(_os.path.abspath(_os.getcwd()))
        _pkg_parent = _os.path.normcase(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        if _sys.path and _os.path.normcase(_os.path.abspath(_sys.path[0])) == _cwd and _pkg_parent != _cwd:
            del _sys.path[0]
    except Exception:  # noqa: BLE001
        pass

import argparse
import hashlib
import json
import math
import os
import sys
from pathlib import Path

from . import exclusion

PROMPT = "UserPromptSubmit"
STOP = "Stop"
BODY_FIELDS = {PROMPT: "prompt", STOP: "last_assistant_message"}


def _sanitize(value):
    if isinstance(value, str):
        return value.encode("utf-8", errors="ignore").decode("utf-8")
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {_sanitize(key): _sanitize(item) for key, item in value.items()}
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite event number")
    return value


def _unique_event_fields(pairs):
    keys = set()
    for key, _ in pairs:
        clean = _sanitize(key)
        if clean in keys:
            raise ValueError("duplicate event field")
        keys.add(clean)
    return dict(pairs)


def _valid_id(value):
    return isinstance(value, str) and bool(value.strip())


def _read_event(event, stream):
    raw = stream.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    original = json.loads(raw, object_pairs_hook=_unique_event_fields)
    if not isinstance(original, dict):
        raise ValueError("expected a JSON object")
    payload = _sanitize(original)
    if payload.get("hook_event_name", event) != event:
        raise ValueError("unexpected hook event name")
    session = payload.get("session_id")
    thread = payload.get("thread_id")
    turn = payload.get("turn_id")
    if any(value is not None and not _valid_id(value) for value in (session, thread)):
        raise ValueError("invalid session or thread ID")
    if session is not None and thread is not None and session != thread:
        raise ValueError("session and thread IDs disagree")
    session = session or thread
    if session is None or not _valid_id(turn):
        raise ValueError("missing session or invalid turn ID")
    body = payload.get(BODY_FIELDS[event])
    if body is not None and not isinstance(body, str):
        raise ValueError("invalid hook body")
    if original != payload or _sanitize(raw) != raw:
        raw = json.dumps(payload, ensure_ascii=False)
    return payload, session, turn, body or "", raw


def _audit_once(memory, event, payload, raw, session, turn):
    from . import paths

    identity = json.dumps([event, session, turn, payload], ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    receipt = Path(paths.MEMORY_DIR) / "audit_seen" / digest[:2] / digest[2:]
    audit = Path(memory.AUDIT_LOG)
    audit.parent.mkdir(parents=True, exist_ok=True)
    with memory._audit_guard():
        if event == STOP:
            _prune_after_stop(memory)
        if receipt.is_file():
            return
        if event == STOP:
            memory._rotate_audit()
        receipt.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": memory._now_ts(), "hook": event, "raw": raw[:4096], "payload": payload}
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with audit.open("ab") as stream:
            stream.write(line.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        receipt.touch()


def _prune_after_stop(memory):
    try:
        memory._prune_turn_files()
    except OSError:
        print("N3MC: could not prune expired turn metadata.", file=sys.stderr)


def _emit(context=None, warning=None):
    response = {}
    if context is not None:
        response["hookSpecificOutput"] = {"hookEventName": PROMPT, "additionalContext": context}
    if warning:
        response["systemMessage"] = warning
    if response:
        print(json.dumps(response, ensure_ascii=False))


def _recall(memory, body, config, server_ready, session, target):
    try:
        if not target and server_ready and memory._FOREIGN_SERVER_ROOT is None:
            memory._hook_repair()
        query = body[:config["search_query_max_chars"]]
        return memory._search_output(query, config, server_ready, session, target=target)
    except Exception as error:
        print(f"N3MC: prompt search failed ({type(error).__name__})", file=sys.stderr)
        return memory.render_placeholder("_(memory search unavailable)_", [])


def handle(event, stream=None):
    if stream is None:
        stream = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        payload, session, turn, body, raw = _read_event(event, stream)
    except (UnicodeError, ValueError) as error:
        print(f"N3MC: invalid {event} input ({type(error).__name__})", file=sys.stderr)
        return 1

    try:
        marked = exclusion.is_marked(session, turn)
        excluded = marked or (event == PROMPT and exclusion.is_save_refusal(body)) or exclusion.payload_has_secrets(payload)
        if excluded and event == PROMPT and not marked:
            exclusion.mark(session, turn)
    except OSError:
        message = "N3MC could not check or record the exclusion. Check the memory data folder."
        print(message, file=sys.stderr)
        _emit(warning=message)
        return 1
    if excluded:
        if event == STOP:
            from . import n3memory as memory
            try:
                with memory._audit_guard():
                    _prune_after_stop(memory)
            except OSError:
                print("N3MC: could not prune expired turn metadata.", file=sys.stderr)
        print(exclusion.EXCLUDED_NOTICE, file=sys.stderr)
        _emit(warning=exclusion.EXCLUDED_NOTICE)
        return 0

    from . import n3memory as memory
    from .project import project_name

    warnings = []
    try:
        _audit_once(memory, event, payload, raw, session, turn)
    except OSError:
        warning = f"N3MC: {event} audit could not be written."
        warnings.append(warning)
        print(warning, file=sys.stderr)
    if not body.strip():
        _emit(warning="\n".join(warnings))
        return 0

    context = None
    failed = False
    try:
        config = memory._load_config()
        target = memory._connected_target(config)
        server_ready = False if target else memory._ensure_server_for_save(config)
        if event == PROMPT:
            context = _recall(memory, body, config, server_ready, session, target)
        role = "user" if event == PROMPT else "claude"
        chunks = memory.add_chunk_prefixes(memory.chunk_text(memory.purify_text(body)), role)
        project = project_name(payload.get("cwd")) if target else None
        for chunk in chunks:
            remote = target or (server_ready and memory._FOREIGN_SERVER_ROOT is None)
            status, _ = memory._save_record(
                chunk, config, server_ready, agent_name="codex", session_id=session,
                turn_id=turn, target=target, project=project, fallback=not remote,
            )
            if remote and status == "error":
                if target:
                    failed = True
                    break
                server_ready = False
                status, _ = memory._save_record(
                    chunk, config, False, agent_name="codex", session_id=session, turn_id=turn,
                )
            failed = failed or status == "error"
    except Exception as error:
        print(f"N3MC: {event} could not finish ({type(error).__name__})", file=sys.stderr)
        failed = True

    if failed:
        warnings.append(memory.FATAL_WARNING)
        print(memory.FATAL_WARNING, file=sys.stderr)
    _emit(context, "\n".join(warnings))
    return int(failed and context is None)


def _utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def prompt_main():
    _utf8_streams()
    return handle(PROMPT)


def stop_main():
    _utf8_streams()
    return handle(STOP)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="n3memorycore_free_codex.codex_entry")
    flags = parser.add_mutually_exclusive_group(required=True)
    flags.add_argument("--prompt", action="store_true")
    flags.add_argument("--stop", action="store_true")
    return prompt_main() if parser.parse_args(argv).prompt else stop_main()


if __name__ == "__main__":
    raise SystemExit(main())
