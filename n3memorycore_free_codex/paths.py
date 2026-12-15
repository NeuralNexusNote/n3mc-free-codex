"""Data paths, persistent configuration, audit records and notices."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import monotonic, sleep, time
from uuid import uuid4


HOME_DIR = Path(os.environ.get("N3MC_FREE_CODEX_HOME") or Path.home() / ".n3mc-free-codex").expanduser().resolve()
MEMORY_DIR = HOME_DIR / ".memory"
CONFIG_FILE = HOME_DIR / "config.json"
DB_PATH = MEMORY_DIR / "n3memory.db"
PID_FILE = MEMORY_DIR / "n3mc.pid"
AUDIT_LOG = MEMORY_DIR / "audit.log"
NOTICES_FILE = MEMORY_DIR / "notices.json"
SERVER_LOG = MEMORY_DIR / "server.log"
SERVER_START_FAILED = MEMORY_DIR / "server_start_failed"


def python_cmd(*, isolated=False):
    if isolated or sys.flags.isolated:
        return [sys.executable] + ["-I"]
    try:
        if sys.version_info >= (3, 11) and Path.cwd() != Path(__file__).resolve().parent.parent:
            return [sys.executable, "-P"]
    except OSError:
        pass
    return [sys.executable]


def utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="")


DEFAULT_CONFIG = {
    "owner_id": None, "local_id": None, "bind_host": "127.0.0.1", "server_port": 18526,
    "connect_server_port": None, "connect_server_root": None,
    "embed_model": "intfloat/multilingual-e5-base", "half_life_days": 90, "bm25_min_threshold": 0.1,
    "search_result_limit": 20, "min_score": 0.2, "search_query_max_chars": 2000, "vector_min_cos": 0.85,
    "relative_min_score_ratio": 0.6, "min_results": 3, "pair_top_n": 3, "pair_max_chars": 3000,
    "version_order_enabled": True, "version_sim_threshold": 0.98, "version_min_chars": 100,
    "reply_sim_rerank_enabled": False, "reply_sim_alpha": 0.3, "reply_sim_floor": 0.8,
    "reply_sim_span": 0.15, "weak_related_bonus": 0.025, "pair_dedupe_enabled": True,
}
DAY = 86400
RETENTION = 30 * DAY
AUDIT_LIMIT = 50 * 1024 * 1024


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def diagnostic(message):
    print(message, file=sys.stderr)


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def lock(path, *, timeout=10, stale=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    end = monotonic() + timeout
    token = uuid4().hex
    while True:
        try:
            with path.open("x", encoding="ascii") as stream:
                stream.write(token)
            break
        except FileExistsError:
            try:
                if time() - path.stat().st_mtime > stale:
                    path.unlink()
                    continue
            except FileNotFoundError:
                continue
            if monotonic() >= end:
                raise TimeoutError(f"could not acquire {path.name}")
            sleep(0.05)
    try:
        yield
    finally:
        try:
            if path.read_text(encoding="ascii") == token:
                path.unlink()
        except FileNotFoundError:
            pass


def _strip_group_other(path):
    """POSIX: take the group and other bits off ``path`` (an earlier version may have made it 0664 / 0775).
    A failing chmod is ignored."""
    if os.name == "nt":
        return
    try:
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o077:
            os.chmod(path, mode & 0o700)
    except OSError:
        pass


def _private_dirs(log):
    """The log's folder (``.memory``) and the data folder above it: created 0700 and kept 0700."""
    log = Path(log)
    folders = (log.parent.parent, log.parent) if log.parent.name == ".memory" else (log.parent,)
    for folder in folders:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _strip_group_other(folder)


def _open_private_append(path):
    """Open ``path`` for appending; a new file is created 0600 (only the user can read audit.log)."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600),
                     "ab", buffering=0)


def _append_audit(row):
    _private_dirs(AUDIT_LOG)
    with _open_private_append(AUDIT_LOG) as stream:
        stream.write((json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
    _strip_group_other(AUDIT_LOG)
    _strip_group_other(AUDIT_LOG.with_name("audit.log.1"))


def _rotate_audit():
    try:
        if AUDIT_LOG.stat().st_size > AUDIT_LIMIT:
            AUDIT_LOG.replace(AUDIT_LOG.with_name("audit.log.1"))
    except FileNotFoundError:
        pass


def _cleanup(force):
    stamp = MEMORY_DIR / "cleanup.stamp"
    now = time()
    if not force and stamp.is_file() and now - stamp.stat().st_mtime < DAY:
        return
    receipts = MEMORY_DIR / "audit_receipts"
    for entry in [*MEMORY_DIR.glob("skip_*"), *receipts.glob("*/*")]:
        try:
            if entry.is_file() and now - entry.stat().st_mtime > RETENTION:
                entry.unlink()
        except FileNotFoundError:
            pass
    for group in receipts.glob("*"):
        if group.is_dir() and not any(group.iterdir()):
            group.rmdir()
    stamp.touch()


def housekeeping(*, force=False):
    with lock(MEMORY_DIR / "audit.lock"):
        _rotate_audit()
        _cleanup(force)


def audit_event(event, raw, payload):
    canonical = json.dumps([event, payload], sort_keys=True, ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    receipt = MEMORY_DIR / "audit_receipts" / digest[:2] / digest[2:]
    with lock(MEMORY_DIR / "audit.lock"):
        if event == "Stop":
            _rotate_audit()
            try:
                _cleanup(False)
            except OSError:
                diagnostic("N3MC: could not prune expired turn metadata.")
        if not receipt.is_file():
            receipt.parent.mkdir(parents=True, exist_ok=True)
            _append_audit({"ts": timestamp(), "hook": event, "raw": raw[:4096], "payload": payload})
            receipt.touch()


def audit_system_prompt():
    with lock(MEMORY_DIR / "audit.lock"):
        _append_audit({"hook": "UserPromptSubmit", "stage": "skipped", "reason": "system_prompt"})


def _notices():
    try:
        data = json.loads(NOTICES_FILE.read_bytes())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def notify(key, message):
    diagnostic(f"N3MC notice: {message}")
    try:
        with lock(MEMORY_DIR / "notices.lock"):
            data = _notices()
            entry = data.get(key)
            if isinstance(entry, dict) and entry.get("message") == message:
                return
            data[key] = {"message": message, "last_shown": None}
            atomic_write(NOTICES_FILE, json_bytes(data))
        with lock(MEMORY_DIR / "audit.lock"):
            _append_audit({"ts": timestamp(), "hook": "notice", "key": key, "message": message})
    except OSError as error:
        diagnostic(f"N3MC: could not persist notice {key}: {error}")


def clear_notice(key):
    if key not in _notices():
        return
    try:
        with lock(MEMORY_DIR / "notices.lock"):
            data = _notices()
            if key in data:
                del data[key]
                atomic_write(NOTICES_FILE, json_bytes(data))
    except OSError as error:
        diagnostic(f"N3MC: could not clear notice {key}: {error}")


def take_notices():
    if not NOTICES_FILE.exists():
        return []
    messages, now = [], time()
    try:
        with lock(MEMORY_DIR / "notices.lock"):
            data = _notices()
            for entry in data.values():
                if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                    continue
                last = entry.get("last_shown")
                if type(last) not in (int, float) or not 0 <= last <= now or now - last >= DAY:
                    messages.append(entry["message"])
                    entry["last_shown"] = now
            if messages:
                atomic_write(NOTICES_FILE, json_bytes(data))
    except OSError as error:
        diagnostic(f"N3MC: could not update notices: {error}")
    return messages


def _config_value_ok(key, value):
    default = DEFAULT_CONFIG[key]
    if default is None:
        return True
    if type(default) in (bool, str):
        return type(value) is type(default) and (type(value) is bool or bool(value.strip()))
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        return False
    if key == "server_port":
        return type(value) is int and 1 <= value <= 65535
    if key == "search_result_limit":
        return type(value) is int and 1 <= value <= 1365
    if key in {"pair_top_n", "pair_max_chars", "search_query_max_chars", "version_min_chars", "min_results"}:
        return type(value) is int and value >= (0 if key == "min_results" else 1)
    if key in {"half_life_days", "reply_sim_span"}:
        return value > 0
    if key == "bm25_min_threshold":
        return value >= 0
    return 0 <= value <= 1


def _recover_ids():
    values = {}
    if DB_PATH.is_file():
        try:
            conn = sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                for key in ("owner_id", "local_id"):
                    try:
                        row = conn.execute(f"""SELECT {key} FROM memories WHERE {key} IS NOT NULL AND {key}<>''
                                    GROUP BY {key} ORDER BY count(*) DESC, {key} LIMIT 1""").fetchone()
                        if row:
                            values[key] = row[0]
                    except sqlite3.DatabaseError:
                        continue
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return {key: values.get(key) or str(uuid4()) for key in ("owner_id", "local_id")}


def _decode(raw):
    def invalid(value):
        raise ValueError(f"invalid JSON number: {value}")

    data = json.loads(raw, parse_constant=invalid)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _read_or_create():
    try:
        return CONFIG_FILE.read_bytes()
    except FileNotFoundError:
        data = json_bytes(dict(DEFAULT_CONFIG, **_recover_ids()))
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return data


def _load_and_fill():
    try:
        raw = _read_or_create()
    except FileExistsError:
        raw = CONFIG_FILE.read_bytes()
    try:
        stored = _decode(raw)
    except (ValueError, UnicodeError):
        notify("config_unreadable", f"Could not read {CONFIG_FILE}. Using defaults.")
        clear_notice("config_type")
        return dict(DEFAULT_CONFIG, **_recover_ids()), raw
    clear_notice("config_unreadable")
    bad = [key for key, value in stored.items() if key in DEFAULT_CONFIG and not _config_value_ok(key, value)]
    result = dict(DEFAULT_CONFIG, **stored)
    if any(not result[key] for key in ("owner_id", "local_id")):
        for key, value in _recover_ids().items():
            result[key] = result[key] or value
    if bad:
        notify("config_type", "Using defaults for invalid config values: " + ", ".join(bad))
        result.update({key: DEFAULT_CONFIG[key] for key in bad})
    else:
        clear_notice("config_type")
        if result != stored:
            raw = json_bytes(result)
            atomic_write(CONFIG_FILE, raw)
    return result, raw


def load_config():
    try:
        with lock(MEMORY_DIR / "config.lock"):
            return _load_and_fill()
    except TimeoutError:
        return _load_and_fill()


def compute_code_version(raw, package=None):
    folder = package or Path(__file__).parent
    digest = hashlib.sha256()
    for source in sorted(folder.rglob("*.py"), key=lambda file: file.relative_to(folder).as_posix()):
        if "__pycache__" not in source.parts:
            digest.update(source.relative_to(folder).as_posix().encode("utf-8"))
            digest.update(source.read_bytes())
    try:
        raw = json.dumps(json.loads(raw), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        pass
    digest.update(raw or b"")
    return digest.hexdigest()[:16]
