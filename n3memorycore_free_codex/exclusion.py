"""Identify explicit refusals and credential-bearing events before audit or storage."""

import hashlib
import os
import re
import unicodedata

from . import paths

EXCLUDED_NOTICE = "This turn was excluded from memory (a save refusal or a credential was detected)."
_en_refusal = re.compile(
    r"""^(?:please\s+)?(?:(?:do\s+not|don['’]t|never|must\s+not|stop)\s+(?:save|saving|record|recording|remember|remembering|store|storing|log|logging)\s+(?:(?:this|the|my)\s+)?(?:turn|conversation|chat|reply|message|content|request|text|exchange|anything|it|this)(?:\s+(?:please|in memory))?|off\s+the\s+record)$""",
    re.I,
)
_jp_refusal = re.compile(
    r"^(?:(?:この(?:会話|チャット|ターン|回答|返答|発言|内容|メッセージ|やりとり)|これ|ここ)(?:の|は|を|については)?\s*)?"
    r"(?:(?:保存|記録|記憶)(?:しない(?:で(?:ください|下さい|ほしい)?|こと)?|は(?:やめて|止めて)(?:ください|下さい)?|を(?:やめて|止めて)(?:ください|下さい)?)"
    r"|覚えないで(?:ください|下さい)?|残さないで(?:ください|下さい)?)$"
)
_keys = r"(?:api[-_\s]*key|access[-_\s]*token|client[-_\s]*secret|password|passwd|secret(?:[-_\s]*key)?|パスワード|認証トークン)"
_key_only = re.compile(_keys, re.I)
_assignment = re.compile(rf"""(?<![\w.-])["'`]?{_keys}["'`]?\s*[:=：]\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|`([^`\r\n]*)`|([^\s,;，、}}\]]+))""", re.I)
_tokens = re.compile(
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{16,}|"
    r"\bgithub_pat_[A-Za-z0-9_]{16,}|\bAKIA[A-Z0-9]{16}\b|\bAIza[\w-]{30,}|"
    r"\b(?i:Bearer)\s+[A-Za-z0-9._~+/=-]{16,}|\bsk-(?=[\w-]*\d)[A-Za-z0-9_-]{12,}"
)


def is_save_refusal(text):
    for sentence in re.split(r"[\r\n\v\f\x85\u2028\u2029。！？!?]+|\.(?:\s|$)", text):
        clean = sentence.strip().strip(".,、：: ")
        if _en_refusal.fullmatch(clean) or _jp_refusal.fullmatch(clean):
            return True
    return False


def _looks_secret(value, *, literal=True):
    value = value.strip()
    if len(value) < 6 or re.fullmatch(r"(?i)(?:x+|\*+|example|placeholder|changeme|dummy(?:[-_]value)?|redacted)", value):
        return False
    if value.startswith(("$", "<", "{", "os.", "process.env.", "getenv(", "settings.", "config.")):
        return False
    if not literal and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*|\[[^\]]*)*", value):
        if "." in value or "[" in value or ("_" in value and not any(char.isdigit() for char in value)):
            return False
    if not value.isascii() or any(ch.isspace() for ch in value):
        return False
    if len(value) >= 16:
        return True
    if value.isalpha():
        return not (value.islower() or value.isupper() or value == value.capitalize())
    return any(ch.isdigit() or unicodedata.category(ch)[0] in "SP" for ch in value)


def _secret_text(text):
    if _tokens.search(text):
        return True
    for match in _assignment.finditer(text):
        literal = match[4] is None
        value = next(group for group in match.groups() if group is not None)
        if _looks_secret(value, literal=literal):
            return True
    return False


def payload_has_secrets(payload):
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _secret_text(item):
                return True
        elif isinstance(item, dict):
            for key, value in item.items():
                if isinstance(value, str) and _key_only.fullmatch(key) and _looks_secret(value):
                    return True
                stack.extend((key, value))
        elif isinstance(item, list):
            stack.extend(item)
    return False


def marker_path(session_id, turn_id):
    key = hashlib.sha256((session_id + "\0" + turn_id).encode("utf-8")).hexdigest()
    return paths.MEMORY_DIR / f"skip_{key}"


def is_marked(session_id, turn_id):
    try:
        marker_path(session_id, turn_id).stat()
        return True
    except FileNotFoundError:
        return False


def mark(session_id, turn_id):
    marker = marker_path(session_id, turn_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("xb") as stream:
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        pass
