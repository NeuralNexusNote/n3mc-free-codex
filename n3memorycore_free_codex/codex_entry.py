"""Handle one Codex event from standard input."""

import os as _os
import sys as _sys

if __name__ == "__main__":
    try:
        _cwd = _os.path.normcase(_os.path.abspath(_os.getcwd()))
        _parent = _os.path.normcase(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        if _sys.path and _os.path.normcase(_os.path.abspath(_sys.path[0])) == _cwd != _parent:
            del _sys.path[0]
    except OSError:
        pass

import argparse
import json
import math
import sys

from . import codex_app, exclusion, paths
from .core import processor
from .project import project_name

PROMPT = "UserPromptSubmit"
STOP = "Stop"


class InvalidHookEvent(ValueError):
    """A validation error whose diagnostic contains no input values."""


def _unique_fields(pairs):
    output = {}
    for key, value in pairs:
        key = processor.sanitize_text(key)
        if key in output:
            raise InvalidHookEvent("duplicate JSON field")
        output[key] = value
    return output


def _sanitize(value):
    if isinstance(value, str):
        return processor.sanitize_text(value)
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidHookEvent("nonfinite JSON number")
    return value


def _read_event(stream, event):
    raw = stream.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    parsed = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(parsed, dict):
        raise InvalidHookEvent("the hook event must be a JSON object")
    payload = _sanitize(parsed)
    if payload.get("hook_event_name", event) != event:
        raise InvalidHookEvent("wrong hook event name")
    session, thread, turn = (payload.get(key) for key in ("session_id", "thread_id", "turn_id"))
    for value in (session, thread, turn):
        if value is not None and (not isinstance(value, str) or not value.strip() or "\0" in value):
            raise InvalidHookEvent("invalid conversation identifier")
    if session and thread and session != thread:
        raise InvalidHookEvent("session_id and thread_id disagree")
    if not (session or thread) or not turn:
        raise InvalidHookEvent("missing conversation or turn identifier")
    field = "prompt" if event == PROMPT else "last_assistant_message"
    body = payload.get(field)
    if body is not None and not isinstance(body, str):
        raise InvalidHookEvent(f"{field} must be a string or null")
    if parsed != payload or processor.sanitize_text(raw) != raw or _keys_were_sanitized(parsed, raw):
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return payload, raw, session or thread, turn, body or ""


def _keys_were_sanitized(payload, raw):
    # The hook's key decoder normalizes surrogate-bearing keys before duplicate checks.
    return "\\u" in raw.lower() and json.loads(raw) != payload


def _emit(context=None, warnings=()):
    response = {}
    if context is not None:
        response["hookSpecificOutput"] = {"hookEventName": PROMPT, "additionalContext": context}
    if warnings:
        response["systemMessage"] = "\n".join(warnings)
    if response:
        print(json.dumps(response, ensure_ascii=False))


def _exclusion(event, payload, session, turn, body):
    try:
        marked = exclusion.is_marked(session, turn)
        excluded = marked or (event == PROMPT and exclusion.is_save_refusal(body)) or exclusion.payload_has_secrets(payload)
        if excluded and event == PROMPT and not marked:
            exclusion.mark(session, turn)
        return excluded
    except OSError:
        message = exclusion.EXCLUSION_UNRECORDED_NOTICE
        paths.notify("exclusion_write_failed", message)
        _emit(warnings=[message])
        return None


def handle(event, stream=None):
    if stream is None:
        stream = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        payload, raw, session, turn, body = _read_event(stream, event)
    except (TypeError, ValueError, RecursionError, OSError) as error:
        if isinstance(error, InvalidHookEvent):
            reason = str(error)
        elif isinstance(error, json.JSONDecodeError):
            reason = "malformed JSON"
        elif isinstance(error, UnicodeError):
            reason = "invalid UTF-8"
        else:
            reason = type(error).__name__
        paths.diagnostic(f"N3MC: invalid {event} input: {reason}")
        return 1
    # Requests Codex's app wrote itself, and their replies, are not saved (no audit, no notice).
    if event == PROMPT and codex_app.app_generated(body, payload.get("cwd")):
        if not codex_app.mark(paths.MEMORY_DIR, session, turn):
            paths.diagnostic("N3MC: could not mark an app-generated request; its reply may be saved.")
        return 0
    if event == STOP and codex_app.stop_is_app_generated(paths.MEMORY_DIR, session, turn, payload.get("cwd")):
        return 0
    is_system = event == PROMPT and body.startswith(exclusion.SYSTEM_PROMPT_PREFIXES)
    if is_system:
        body = exclusion.strip_leading_reminders(body)
        is_system = not body or body.startswith(exclusion.SYSTEM_PROMPT_PREFIXES)
    excluded = _exclusion(event, payload, session, turn, body)
    if excluded is None:
        return 1
    if excluded:
        if event == STOP:
            try:
                paths.housekeeping()
            except OSError:
                paths.diagnostic("N3MC: could not prune expired turn metadata.")
        paths.diagnostic(exclusion.EXCLUDED_NOTICE)
        _emit(warnings=[exclusion.EXCLUDED_NOTICE])
        return 0
    if is_system:
        warnings = []
        try:
            paths.audit_system_prompt()
        except OSError:
            warning = f"N3MC: {event} audit could not be written."
            paths.diagnostic(warning)
            warnings.append(warning)
        _emit("_No relevant memories found._", warnings)
        return 0
    warnings = []
    try:
        paths.audit_event(event, raw, payload)
    except OSError:
        warning = f"N3MC: {event} audit could not be written."
        paths.diagnostic(warning)
        warnings.append(warning)
    if not body.strip():
        _emit(warnings=warnings)
        return 0

    from . import n3memory

    context = None
    failed = False
    try:
        cfg, target = n3memory.prepare()
        if event == PROMPT:
            if target.port is not None and not target.connected:
                try:
                    target.call("/repair", {"max_records": 200})
                except Exception as error:
                    paths.diagnostic(f"N3MC: prompt repair deferred: {type(error).__name__}")
            try:
                context = n3memory.recall(body, cfg, target, session)
            except Exception as error:
                paths.diagnostic(f"N3MC: prompt recall failed: {type(error).__name__}")
                context = "# Recalled Memory Context\n\nmemory search unavailable\n"
        fields = {"agent_name": "codex", "session_id": session, "turn_id": turn}
        if target.connected and (project := project_name(payload.get("cwd"))):
            fields["project"] = project
        role = "user" if event == PROMPT else "claude"
        chunks = processor.add_chunk_prefixes(processor.chunk_text(processor.purify_text(body)), role)
        for chunk in chunks:
            result, target = n3memory.capture(chunk, cfg, target, fields)
            if result.get("status") == "error":
                failed = True
                if target.connected:
                    break
    except Exception as error:
        paths.diagnostic(f"N3MC: {event} could not finish: {type(error).__name__}")
        failed = True
    if failed:
        paths.notify("save_failed", n3memory.FATAL_WARNING)
        warnings.append(n3memory.FATAL_WARNING)
    _emit(context, warnings)
    return int(failed and context is None)


def prompt_main():
    paths.utf8_streams()
    return handle(PROMPT)


def stop_main():
    paths.utf8_streams()
    return handle(STOP)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="n3mc-free-codex-hook")
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--prompt", action="store_true")
    commands.add_argument("--stop", action="store_true")
    return prompt_main() if parser.parse_args(argv).prompt else stop_main()


if __name__ == "__main__":
    raise SystemExit(main())
