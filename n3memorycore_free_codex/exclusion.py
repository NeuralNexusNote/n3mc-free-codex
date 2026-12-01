"""Explicit save refusals and credentials: the turns that must not reach audit.log, search or the DB.

Imports only the standard library and paths, so the hook entry modules can use it before anything
heavy is loaded.
"""
import hashlib
import os
import re

from . import paths

EXCLUDED_NOTICE = "This turn was excluded from memory (a save refusal or a credential was detected)."
_JA_REQUEST_END = r"(?=[。！!？?、,\s]*$|[。！!？?\r\n\u0085  ])"
_NO_SAVE = re.compile(
    r"(?:保存|記録|記憶)(?:を|は)?(?:しないで(?:ください)?|しなくて(?:も)?(?:いい|よい|大丈夫)|禁止|不要|やめて(?:ください)?|止めて(?:ください)?)"
    + _JA_REQUEST_END + "|"
    + r"(?:(?:記憶に|メモリに)残さないで|覚えないで)(?:ください)?" + _JA_REQUEST_END + "|"
    + r"(?:^|[.!?\r\n\u0085  ]\s*)(?:please\s+)?(?:do not|don['’]t|never)\s+"
    r"(?:save|store|record|remember)\s+(?:(?:this|that)(?:\s+(?:reply|message|turn|conversation|chat))?|anything|our conversation|my (?:message|reply))"
    r"(?:\s+(?:in|to)\s+memory)?(?=\s*(?:[.!?,;\r\n\u0085  ]|$))|"
    r"(?:off the record|do not add (?:this|that) to memory)", re.I)
_SECRETS = re.compile(
    r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----|"
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,})\b|"
    r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}\b", re.I)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?:\b(?:api[_ -]?key|access[_ -]?token|secret|password|passwd)|"
    r"パスワード|秘密鍵|認証トークン)[\"']?\s*[:=：]\s*[\"'`]?(\S+?)(?=[\"'`;,}\]\s]|$)", re.I)


def is_save_refusal(text):
    return bool(text) and bool(_NO_SAVE.search(text))


def has_secrets(text):
    if not text:
        return False
    if _SECRETS.search(text):
        return True
    for match in _CREDENTIAL_ASSIGNMENT.finditer(text):
        value = match.group(1).strip("\"'`")
        if re.match(r"(?:os\.(?:environ|getenv)|getenv\(|process\.env\b|\$|%|<|環境変数)", value, re.I):
            continue
        if re.fullmatch(r"(?:x+|\*+|your[_-]?[a-z_-]+|placeholder|dummy|example|changeme)", value, re.I):
            continue
        if len(value) >= 6 and re.fullmatch(r"[A-Za-z0-9_./+~!@#$%^&*()=:-]+", value):
            return True
    return False


def strings(value):
    """Every string in a JSON value; a key/value pair is also yielded joined, so a nested
    {"password": "..."} is seen like `password: ...`."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str):
                yield f"{key}: {item}"
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def payload_has_secrets(payload):
    return any(has_secrets(s) for s in strings(payload))


def marker_path(session_id, turn_id):
    key = hashlib.sha256(f"{session_id or ''}\0{turn_id or ''}".encode("utf-8", "surrogatepass")).hexdigest()
    return os.path.join(paths.MEMORY_DIR, f"skip_{key}")


def is_marked(session_id, turn_id):
    try:
        os.stat(marker_path(session_id, turn_id))
    except FileNotFoundError:
        return False
    return True


def mark(session_id, turn_id):
    os.makedirs(paths.MEMORY_DIR, exist_ok=True)
    try:
        with open(marker_path(session_id, turn_id), "xb"):
            pass
    except FileExistsError:
        pass
