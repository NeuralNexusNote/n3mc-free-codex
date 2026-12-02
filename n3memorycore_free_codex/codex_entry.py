"""Codex UserPromptSubmit and Stop hooks, using the host's conversation IDs."""
import os as _os
import sys as _sys

if __name__ == "__main__":
    # Drop the caller's current folder from the import path unless this is the source checkout.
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
import os
import sys
import time
from pathlib import Path

from . import exclusion


def _sanitize(value):
    if isinstance(value, str):
        return value.encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {_sanitize(key): _sanitize(item) for key, item in value.items()}
    return value


def _read_event(event, stream):
    raw = stream.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    payload = _sanitize(json.loads(raw))
    if not isinstance(payload, dict):
        raise ValueError("hook event must be a JSON object")
    if payload.get("hook_event_name", event) != event:
        raise ValueError("hook event name does not match the registered handler")
    session = payload.get("session_id")
    thread = payload.get("thread_id")
    for name, value in (("session_id", session), ("thread_id", thread)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"invalid {name}")
    sid = session or thread
    tid = payload.get("turn_id")
    if sid is None or not isinstance(tid, str) or not tid.strip():
        raise ValueError("missing or invalid session or turn ID")
    if session is not None and thread is not None and session != thread:
        raise ValueError("session_id and thread_id disagree")
    key = "prompt" if event == "UserPromptSubmit" else "last_assistant_message"
    text = payload.get(key)
    if text is not None and not isinstance(text, str):
        raise ValueError(f"invalid {key}")
    sanitized_raw = raw if _contains_no_surrogate(raw, payload) else json.dumps(payload, ensure_ascii=False)
    return payload, sid, tid, text or "", sanitized_raw


def _contains_no_surrogate(raw, payload):
    # Escaped lone surrogates are valid JSON text but must be removed from the audit representation.
    return _sanitize(raw) == raw and json.loads(raw) == payload


def _json_output(value):
    print(json.dumps(value, ensure_ascii=False))


def _audit_once(nm, event, payload, raw, sid, tid):
    from . import paths

    identity = hashlib.sha256(
        json.dumps([event, sid, tid, payload], sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    log_path = Path(nm.AUDIT_LOG)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize append, retry detection and rotation across the two hook processes.
    with nm._audit_guard():
        if event == "Stop":
            nm._prune_audit_receipts(time.time() - nm.TURN_FILE_MAX_AGE)
        seen = paths.MEMORY_DIR
        receipt = Path(seen) / "audit_seen" / identity[:2] / identity[2:]
        if receipt.is_file():
            return
        if event == "Stop":
            nm._rotate_audit()
        # The deterministic receipt is made only after the audit line is flushed.
        receipt.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": nm._now_ts(), "hook": event, "raw": raw[:4096], "payload": payload}
        with log_path.open("ab") as log:
            log.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            log.flush()
            os.fsync(log.fileno())
        receipt.touch()


def handle(event, stream=None):
    stream = stream if stream is not None else getattr(sys.stdin, "buffer", sys.stdin)
    try:
        payload, sid, tid, text, raw = _read_event(event, stream)
    except (UnicodeError, ValueError) as e:
        # A JSON exception can contain the body in its repr. Emit only this fixed summary.
        print(f"N3MC: invalid {event} input ({type(e).__name__})", file=sys.stderr)
        return 1
    prompt = event == "UserPromptSubmit"
    try:
        marked = exclusion.is_marked(sid, tid)
        blocked = marked or exclusion.is_save_refusal(text) or exclusion.payload_has_secrets(payload)
        if blocked and prompt and not marked:
            exclusion.mark(sid, tid)
    except OSError:
        print("N3MC: could not read/write the turn exclusion marker", file=sys.stderr)
        if prompt:
            _json_output({"systemMessage": "N3MC could not record the exclusion. Check the memory data folder."})
        return 1
    if blocked:
        print(exclusion.EXCLUDED_NOTICE, file=sys.stderr)
        _json_output({"systemMessage": exclusion.EXCLUDED_NOTICE})
        return 0

    from . import n3memory as nm
    from .project import project_name

    audit_warning = None
    try:
        _audit_once(nm, event, payload, raw, sid, tid)
    except OSError:
        audit_warning = f"N3MC: {event} audit could not be written."
        print(audit_warning, file=sys.stderr)
    if not text.strip():
        if prompt and audit_warning:
            _json_output({"systemMessage": audit_warning})
        return 0
    search = None
    failed = False
    try:
        cfg = nm._load_config()
        target = nm._connected_target(cfg)
        server_ok = False if target else nm.ensure_server(cfg)
        if prompt:
            try:
                if target is None and server_ok and nm._FOREIGN_SERVER_ROOT is None:
                    nm._hook_repair()
                query = text[:cfg["search_query_max_chars"]]
                search = nm._search_output(query, cfg, server_ok, sid, target=target)
            except Exception as exc:
                # A recall failure must not skip capture of the incoming prompt.
                print(f"N3MC: prompt search failed ({type(exc).__name__})", file=sys.stderr)
                search = nm.render_placeholder("_(memory search unavailable)_", [])
        prefix = "user" if prompt else "claude"
        chunks = nm.add_chunk_prefixes(nm.chunk_text(nm.purify_text(text)), prefix)
        project = project_name(payload.get("cwd")) if target else None
        for chunk in chunks:
            status, _ = nm._save_record(chunk, cfg, server_ok, agent_name="codex", session_id=sid,
                                        turn_id=tid, target=target, project=project)
            failed = status == "error" or failed
    except Exception as e:
        print(f"N3MC: {event} could not finish ({type(e).__name__})", file=sys.stderr)
        if search is None:
            return 1
        failed = True
    if prompt:
        output = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": search}}
        warnings = [message for message in (audit_warning, nm.FATAL_WARNING if failed else None) if message]
        if warnings:
            output["systemMessage"] = "\n".join(warnings)
        _json_output(output)
    elif failed:
        print(nm.FATAL_WARNING, file=sys.stderr)
        return 1
    return 0


def _utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def prompt_main():
    _utf8_streams()
    return handle("UserPromptSubmit")


def stop_main():
    _utf8_streams()
    return handle("Stop")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="n3memorycore_free_codex.codex_entry")
    flags = parser.add_mutually_exclusive_group(required=True)
    flags.add_argument("--prompt", action="store_true")
    flags.add_argument("--stop", action="store_true")
    return prompt_main() if parser.parse_args(argv).prompt else stop_main()


if __name__ == "__main__":
    raise SystemExit(main())
