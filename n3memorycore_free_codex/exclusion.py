"""Explicit save refusals and credentials: the turns that must not reach audit.log, search or the DB.

Imports only the standard library and paths, so the hook entry modules can use it before anything
heavy is loaded.
"""
import hashlib
import json
import os
import re

from . import paths

EXCLUDED_NOTICE = "This turn was excluded from memory (a save refusal or a credential was detected)."
_REQUEST_SENTENCE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")
_JA_NO_SAVE = re.compile(
    r"(?:(?:これ|この(?:内容|会話|発言|返答|応答|ターン|やり[と取]り|チャット)|今の話)(?:の|を|は)\s*)?"
    r"(?:(?:保存|記録|記憶)(?:を|は)?\s*(?:しないで(?:ください)?|"
    r"しなくて(?:も)?(?:いい|よい|大丈夫)|禁止|不要|やめて(?:ください)?|止めて(?:ください)?)"
    r"|(?:(?:記憶に|メモリに)残さないで|覚えないで)(?:ください)?)"
    r"[。！!？?]*$")
_EN_NO_SAVE = re.compile(
    r"(?:please\s+)?(?:"
    r"(?:do not|don['’]t|never)\s+(?:save|store|record|remember)\s+"
    r"(?:(?:this|that)\s+(?:reply|message|turn|conversation|chat)|anything|our conversation|my (?:message|reply))"
    r"(?:\s+(?:in|to)\s+memory)?(?=\s*(?:[.!?,;]|$))|"
    r"(?:do not|don['’]t|never)\s+(?:save|store|record|remember)\s+(?:this|that)"
    r"(?:\s+(?:in|to)\s+memory)?[.!?]*$|"
    r"off the record\b|do not add (?:this|that) to memory(?=\s*(?:[.!?,;]|$)))", re.I)
_SECRETS = re.compile(
    r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----|"
    r"\b(?:sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,})\b", re.I)
_BEARER = re.compile(r"\bBearer\s+([A-Za-z0-9._~+/-]{16,}={0,2})", re.I)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?:\b(?:api[_ -]?key|access[_ -]?token|secret|password|passwd)|"
    r"パスワード|秘密鍵|認証トークン)[\"']?\s*[:=：][^\S\r\n]*"
    r"(?:(?P<quote>[\"'`])(?P<quoted>[^\r\n]*?)(?P=quote)|(?P<bare>[^\"'`;,}\]\s]+))", re.I)
_REFERENCE = re.compile(r"[A-Za-z_][A-Za-z_.()\[\]]*")


def is_save_refusal(text):
    for line in (text or "").splitlines():
        for sentence in _REQUEST_SENTENCE.split(line):
            sentence = sentence.strip()
            if _JA_NO_SAVE.match(sentence) or _EN_NO_SAVE.match(sentence):
                return True
    return False


def has_secrets(text):
    if not text:
        return False
    if _SECRETS.search(text):
        return True
    for match in _BEARER.finditer(text):
        token = match.group(1).rstrip(".")
        letters = token.replace("-", "")
        if not (letters.isascii() and letters.isalpha() and (letters.islower() or letters.isupper())):
            return True
    for match in _CREDENTIAL_ASSIGNMENT.finditer(text):
        quoted = match.group("quoted")
        value = quoted if quoted is not None else match.group("bare")
        if re.match(r"(?:os\.(?:environ|getenv)|getenv\(|process\.env\b|\$|%|<|環境変数)", value, re.I):
            continue
        if re.fullmatch(r"(?:x+|\*+|your[_-]?[a-z_-]+|placeholder|dummy|example|changeme)", value, re.I):
            continue
        if quoted is None and _REFERENCE.fullmatch(value):
            continue
        # Short words in field descriptions are not credential values.
        if len(value) < 16 and re.fullmatch(r"[A-Za-z]+", value):
            if value.islower() or value.isupper() or value.istitle():
                continue
        if len(value) >= 6 and re.fullmatch(r"[A-Za-z0-9_./+~!@#$%^&*()=:-]+", value):
            return True
    return False


def strings(value):
    """Yield strings and preserve JSON quotation for nested string assignments."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str):
                yield json.dumps({key: item}, ensure_ascii=False)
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
