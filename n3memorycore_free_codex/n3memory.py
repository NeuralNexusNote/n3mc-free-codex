"""N3MemoryCore main CLI module and the resident FastAPI server.

Commands: --init / --buffer / --search / --list / --recall-thread / --show-turn / --stop / --repair /
--reembed / --hook-submit / --save-claude-turn / --run-server.
"""
import os as _os
import sys as _sys

if __name__ == "__main__":
    # Safe import path. Started as `python -m <package>.<module>`, Python has put the current folder
    # first on sys.path, so a file there named like a module imported below would run inside this
    # program. Drop that entry, unless this package itself lives in the current folder (a source
    # checkout run in place). Nothing else may be imported before this block.
    try:
        _cwd = _os.path.normcase(_os.path.abspath(_os.getcwd()))
        _pkg_parent = _os.path.normcase(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        if _sys.path and _os.path.normcase(_os.path.abspath(_sys.path[0])) == _cwd and _pkg_parent != _cwd:
            del _sys.path[0]
    except Exception:  # noqa: BLE001
        pass

import argparse
import contextlib
import datetime as _datetime
import hashlib
import http.client
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import n3memorycore_free_codex
from .paths import (HOME_DIR, MEMORY_DIR, DB_PATH, PID_FILE, AUDIT_LOG, CONFIG_FILE, NOTICES_FILE,
                    SERVER_LOG, SERVER_START_FAILED, python_cmd)
from .core.database import (
    get_connection, init_db, migrate_schema, insert_memory, insert_memory_once,
    check_exact_duplicate, search_vector, find_unindexed_memories,
    strip_fts_punctuation, serialize_vector,
    fts_index_text, bigram_text, get_meta, set_meta, delete_meta, vec_table_dim, count_memories,
    get_all_memories, get_memories_by_turn_id, FTS_TEXT_RULES, _FTS_PUNCT_RE,
)
from .core.processor import (
    embed_passage, cosine_sim_from_l2, hybrid_search,
    chunk_text, add_chunk_prefixes, purify_text, render_memory_context,
    render_placeholder, sanitize_surrogates, set_embed_model, _fmt_saved, NO_RESULTS,
)
from .core import processor as _processor

try:
    from uuid_extensions import uuid7
except ImportError:  # pragma: no cover - the dependency is required
    uuid7 = None

try:
    import psutil
    _PSUTIL_OK = True
except ImportError:  # pragma: no cover
    psutil = None
    _PSUTIL_OK = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "owner_id": None,
    "local_id": None,
    "bind_host": "127.0.0.1",
    "server_port": 18526,
    "connect_server_port": None,
    "connect_server_root": None,
    "embed_model": "intfloat/multilingual-e5-base",
    "half_life_days": 90,
    "bm25_min_threshold": 0.1,
    "search_result_limit": 20,
    "min_score": 0.2,
    "search_query_max_chars": 2000,
    "vector_min_cos": 0.82,
    "fts_stopwords": True, "kw_only_min_terms": 3, "top_matches_max": 5,
    "cross_lang_min_cos": 0.80, "semantic_rescue_min_cos": 0.80, "semantic_rescue_margin": 0.02,
    "relative_min_score_ratio": 0.6,
    "min_results": 3,
    "pair_top_n": 3,
    "pair_max_chars": 3000,
    "version_order_enabled": True,
    "version_sim_threshold": 0.98,
    "version_min_chars": 100,
    "reply_sim_rerank_enabled": False,
    "reply_sim_alpha": 0.3,
    "reply_sim_floor": 0.80,
    "reply_sim_span": 0.15,
    "weak_related_bonus": 0.025,
    # no chunk twice in one injected block (pair_dedupe_enabled)
    "pair_dedupe_enabled": True,
}

# Settings used to exercise the ranking rules from the generation guide.
SPEC_SEARCH_SETTINGS = {
    "vector_min_cos": 0.85,
    "fts_stopwords": False,
    "kw_only_min_terms": 0,
    "top_matches_max": 0,
    "cross_lang_min_cos": 0,
    "semantic_rescue_min_cos": 0,
}

# key -> (kind, low, low_inclusive, high)   kind: "int" (JSON integer only) or "num" (int or float)
_CONFIG_RANGES = {
    "server_port": ("int", 1, True, 65535),
    "search_result_limit": ("int", 1, True, 1365),
    "pair_top_n": ("int", 1, True, None),
    "pair_max_chars": ("int", 1, True, None),
    "search_query_max_chars": ("int", 1, True, None),
    "version_min_chars": ("int", 1, True, None),
    "min_results": ("int", 0, True, None),
    "half_life_days": ("num", 0, False, None),
    "bm25_min_threshold": ("num", 0, True, None),
    "min_score": ("num", 0, True, 1),
    "vector_min_cos": ("num", 0, True, 1),
    "kw_only_min_terms": ("int", 0, True, None),
    "top_matches_max": ("int", 0, True, None),
    "cross_lang_min_cos": ("num", 0, True, 1),
    "semantic_rescue_min_cos": ("num", 0, True, 1),
    "semantic_rescue_margin": ("num", 0, True, 1),
    "relative_min_score_ratio": ("num", 0, True, 1),
    "version_sim_threshold": ("num", 0, True, 1),
    "reply_sim_alpha": ("num", 0, True, 1),
    "reply_sim_floor": ("num", 0, True, 1),
    "reply_sim_span": ("num", 0, False, None),
    "weak_related_bonus": ("num", 0, True, 1),
}


HTTP_TIMEOUT = 30
HEALTH_TIMEOUT = 5
SERVER_WAIT_SECONDS = 60
POLL_INTERVAL = 0.5
PORT_FREE_WAIT = 15
PORT_FREE_INTERVAL = 0.3
START_FAILED_COOLDOWN = 300
EMPTY_PID_GRACE = 60
SERVER_LOG_MAX = 1024 * 1024
AUDIT_ROTATE_BYTES = 50 * 1024 * 1024
AUDIT_RAW_MAX = 4096
TURN_FILE_MAX_AGE = 30 * 86400
TURN_FILE_PRUNE_INTERVAL = 86400
NOTICE_INTERVAL = 86400
REPAIR_BATCH = 200
HOOK_REPAIR_MAX = 20
HOOK_TIMEOUT_SECONDS = 120
LEGACY_ROOT = "(unknown: the server did not report its folder)"
MIN_TS = "0001-01-01T00:00:00+00:00"
MAX_TS = "9999-12-31T23:59:59.999999+00:00"

_sleep = time.sleep

# Module state
_CFG = None
_CONFIG_RAW = None
_FOREIGN_SERVER_ROOT = None
_NO_SERVER_REASON = None
_QUICK_CHECK_DONE = False
_CLI_SESSION_ID = str(uuid.uuid4())


def _mem(name):
    return os.path.join(MEMORY_DIR, name)


def _ensure_dirs():
    os.makedirs(MEMORY_DIR, exist_ok=True)


def _now_ts():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _new_id():
    return str(uuid7()) if uuid7 is not None else str(uuid.uuid4())


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _err(msg):
    try:
        print(msg, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# audit.log and notices
# ---------------------------------------------------------------------------

def _audit(record):
    try:
        _ensure_dirs()
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: audit.log could not be written ({type(e).__name__}: {e})")


def _atomic_write_bytes(path, data: bytes):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _read_notices():
    try:
        with open(NOTICES_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_notices(d):
    _atomic_write_bytes(NOTICES_FILE, (json.dumps(d, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


NOTICES_LOCK_WAIT = 2.0
NOTICES_LOCK_STALE = 10.0


@contextlib.contextmanager
def _notices_lock():
    """Serialise the read-modify-write of notices.json between processes and threads with a lock file
    made by exclusive create; otherwise two hooks writing notices at the same time keep only one of
    them. A lock older than NOTICES_LOCK_STALE seconds was left by a killed process and is removed;
    after NOTICES_LOCK_WAIT seconds the write goes on without the lock rather than holding up a hook."""
    lock = NOTICES_FILE + ".lock"
    deadline = time.monotonic() + NOTICES_LOCK_WAIT
    held = False
    while True:
        try:
            os.makedirs(os.path.dirname(lock) or ".", exist_ok=True)
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
            break
        except OSError:
            try:
                if time.time() - os.path.getmtime(lock) > NOTICES_LOCK_STALE:
                    os.remove(lock)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    try:
        yield
    finally:
        if held:
            try:
                os.remove(lock)
            except OSError:
                pass


def _notify(key, message):
    """A notice a person has to act on: stderr, audit.log (once) and notices.json."""
    _err(f"N3MC notice: {message}")
    try:
        with _notices_lock():
            d = _read_notices()
            cur = d.get(key)
            if isinstance(cur, dict) and cur.get("message") == message:
                return
            d[key] = {"message": message, "last_shown": None}
            _write_notices(d)
        _audit({"ts": _now_ts(), "hook": "notice", "key": key, "message": message})
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: notices.json could not be written ({type(e).__name__}: {e})")


def _clear_notice(key):
    try:
        with _notices_lock():
            d = _read_notices()
            if key in d:
                del d[key]
                _write_notices(d)
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: notices.json could not be written ({type(e).__name__}: {e})")


def _take_notices():
    """The notices to show now (each key at most once per 24 hours)."""
    try:
        with _notices_lock():
            d = _read_notices()
            now = time.time()
            out, changed = [], False
            for key, v in d.items():
                if not isinstance(v, dict):
                    continue
                last = v.get("last_shown")
                if isinstance(last, bool) or not isinstance(last, (int, float)):
                    last = None
                if last is None or now - last >= NOTICE_INTERVAL:
                    out.append(str(v.get("message", "")))
                    v["last_shown"] = now
                    changed = True
            if changed:
                _write_notices(d)
        return out
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: notices could not be read ({type(e).__name__}: {e})")
        return []


# ---------------------------------------------------------------------------
# config.json
# ---------------------------------------------------------------------------

def _config_value_ok(key, value) -> bool:
    if key == "connect_server_port":
        return value is None or (type(value) is int and 1 <= value <= 65535)
    if key == "connect_server_root":
        return value is None or (isinstance(value, str) and os.path.isabs(value))
    if key not in DEFAULT_CONFIG:
        return True
    default = DEFAULT_CONFIG[key]
    if default is None:
        return True
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(value, bool):
        return False
    rng = _CONFIG_RANGES.get(key)
    if rng is None:
        return isinstance(value, type(default))
    kind, low, low_inc, high = rng
    if kind == "int":
        if not isinstance(value, int):
            return False
    else:
        if not isinstance(value, (int, float)):
            return False
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return False
    if low is not None:
        if low_inc and value < low:
            return False
        if not low_inc and value <= low:
            return False
    if high is not None and value > high:
        return False
    return True


def _read_config_file():
    """('missing', None, None) | ('ok', raw, obj) | ('bad', raw, reason)."""
    for attempt in range(21):
        try:
            with open(CONFIG_FILE, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return "missing", None, None
        except OSError as e:
            return "bad", None, f"{type(e).__name__}: {e}"
        reason = None
        obj = None
        try:
            obj = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(obj, dict):
                reason = "the top level is not a JSON object"
        except (ValueError, UnicodeDecodeError) as e:
            reason = f"{type(e).__name__}: {e}"
        if reason is None:
            return "ok", raw, obj
        try:
            fresh = time.time() - os.path.getmtime(CONFIG_FILE) <= 2
        except OSError:
            fresh = False
        if fresh and attempt < 20:
            time.sleep(0.05)
            continue
        return "bad", raw, reason
    return "bad", None, "unreadable"


def _recover_ids_from_db():
    owner = local = None
    if not os.path.exists(DB_PATH):
        return None, None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            r = conn.execute("SELECT owner_id FROM memories WHERE owner_id IS NOT NULL "
                             "GROUP BY owner_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
            owner = r[0] if r else None
            r = conn.execute("SELECT local_id FROM memories WHERE local_id IS NOT NULL "
                             "GROUP BY local_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
            local = r[0] if r else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None, None
    return owner, local


def _dump_config(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _acquire_config_lock(timeout=10.0):
    lock = _mem("config.lock")
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > 10:
                    os.remove(lock)
                    continue
            except OSError:
                pass
        except OSError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _release_config_lock():
    try:
        os.remove(_mem("config.lock"))
    except OSError:
        pass


def _valid_id(v):
    return isinstance(v, str) and v.strip() != ""


def _with_valid_ids(obj):
    new = dict(obj)
    if not (_valid_id(new.get("owner_id")) and _valid_id(new.get("local_id"))):
        db_owner, db_local = _recover_ids_from_db()
        if not _valid_id(new.get("owner_id")):
            new["owner_id"] = db_owner or str(uuid.uuid4())
        if not _valid_id(new.get("local_id")):
            new["local_id"] = db_local or str(uuid.uuid4())
    return new


def _invalid_config_keys(obj):
    return [key for key, value in obj.items() if not _config_value_ok(key, value)]


def _fill_missing(obj):
    """Fill IDs (under the lock, re-reading the file) and missing default keys. Returns (obj, raw)."""
    need_ids = not (_valid_id(obj.get("owner_id")) and _valid_id(obj.get("local_id")))
    locked = False
    if need_ids:
        locked = _acquire_config_lock()
    try:
        if need_ids:
            state, raw, again = _read_config_file()
            if state == "ok":
                obj = again
                if _invalid_config_keys(obj):
                    return _with_valid_ids(obj), raw
        new = _with_valid_ids(obj)
        for k, v in DEFAULT_CONFIG.items():
            if k not in new:
                new[k] = v
        data = _dump_config(new)
        _atomic_write_bytes(CONFIG_FILE, data)
        return new, data
    finally:
        if locked:
            _release_config_lock()


def _load_config():
    """Read config.json (never overwrite a file that cannot be read) and return the settings."""
    global _CFG, _CONFIG_RAW
    _ensure_dirs()
    for _ in range(3):
        state, raw, obj = _read_config_file()
        if state != "missing":
            break
        cfg = dict(DEFAULT_CONFIG)
        owner, local = _recover_ids_from_db()
        cfg["owner_id"] = owner or str(uuid.uuid4())
        cfg["local_id"] = local or str(uuid.uuid4())
        data = _dump_config(cfg)
        try:
            with open(CONFIG_FILE, "xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            continue  # another process created it first: read that file
        _CONFIG_RAW = data
        _CFG = cfg
        _clear_notice("config_unreadable")
        _clear_notice("config_type")
        set_embed_model(cfg["embed_model"])
        return cfg
    if state == "bad":
        cfg = dict(DEFAULT_CONFIG)
        owner, local = _recover_ids_from_db()
        cfg["owner_id"] = owner or str(uuid.uuid4())
        cfg["local_id"] = local or str(uuid.uuid4())
        _notify("config_unreadable", f"{CONFIG_FILE} cannot be read ({obj}). N3MC runs with default settings "
                                     "and did not change the file. Fix the file; the notice disappears once it can be read.")
        _CONFIG_RAW = raw
        _CFG = cfg
        set_embed_model(cfg["embed_model"])
        return cfg
    if state == "missing":  # pragma: no cover - created and removed repeatedly
        raise RuntimeError(f"{CONFIG_FILE} could not be created")
    missing_keys = [k for k in DEFAULT_CONFIG if k not in obj]
    if _invalid_config_keys(obj):
        obj = _with_valid_ids(obj)
    elif missing_keys or not (_valid_id(obj.get("owner_id")) and _valid_id(obj.get("local_id"))):
        try:
            obj, raw = _fill_missing(obj)
        except OSError as e:
            _err(f"N3MC: {CONFIG_FILE} could not be updated ({type(e).__name__}: {e})")
            obj = _with_valid_ids(obj)
    cfg = dict(DEFAULT_CONFIG)
    bad = _invalid_config_keys(obj)
    cfg.update((k, v) for k, v in obj.items() if k not in bad)
    _clear_notice("config_unreadable")
    if bad:
        _notify("config_type", f"{CONFIG_FILE}: these settings have a wrong type or a value out of range and "
                               f"were ignored (the defaults are used): {', '.join(sorted(bad))}. "
                               "Write numbers without quotes.")
    else:
        _clear_notice("config_type")
    _CONFIG_RAW = raw
    _CFG = cfg
    set_embed_model(cfg["embed_model"])
    return cfg


def compute_code_version(config_bytes, pkg_dir=None) -> str:
    """SHA-256 (first 16 hex digits) of every .py file of the package and of config.json."""
    pkg = pkg_dir or os.path.dirname(os.path.abspath(n3memorycore_free_codex.__file__))
    files = []
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn.endswith(".py"):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, pkg).replace(os.sep, "/")
                files.append((rel, full))
    h = hashlib.sha256()
    for rel, full in sorted(files):
        h.update(rel.encode("utf-8") + b"\0")
        with open(full, "rb") as f:
            h.update(f.read())
        h.update(b"\0")
    if config_bytes is not None:
        try:
            canon = json.dumps(json.loads(config_bytes.decode("utf-8-sig")), sort_keys=True).encode("utf-8")
        except (ValueError, UnicodeDecodeError):
            canon = config_bytes
        h.update(b"config\0" + canon)
    return h.hexdigest()[:16]


def _client_code_version():
    return compute_code_version(_CONFIG_RAW)


def _current_port(cfg=None):
    cfg = cfg or _CFG
    return int(cfg["server_port"]) if cfg else DEFAULT_CONFIG["server_port"]


# ---------------------------------------------------------------------------
# HTTP client (never through a proxy, never with an Origin header)
# ---------------------------------------------------------------------------

def _request(method, path, body=None, timeout=HTTP_TIMEOUT, port=None):
    port = port or _current_port()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8")
    return json.loads(text) if text else None


def _post(path, body=None, timeout=HTTP_TIMEOUT, port=None):
    return _request("POST", path, body if body is not None else {}, timeout=timeout, port=port)


def _get(path, timeout=HEALTH_TIMEOUT, port=None):
    return _request("GET", path, None, timeout=timeout, port=port)


def _health(port=None, timeout=HEALTH_TIMEOUT):
    try:
        h = _get("/health", timeout=timeout, port=port)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(h, dict):
        return None
    root = h.get("root")
    if "root" in h and (not isinstance(root, str) or not root.strip() or "\0" in root):
        return {**h, "root": None}
    return h


def _request_shutdown(port=None) -> bool:
    r = _post("/shutdown", {"root": HOME_DIR}, timeout=HEALTH_TIMEOUT, port=port)
    return isinstance(r, dict) and r.get("status") == "ok"


# ---------------------------------------------------------------------------
# Server check, replacement and start
# ---------------------------------------------------------------------------

def _health_decision(health) -> str:
    if not health:
        return "none"
    root = health.get("root")
    if not root:
        return "legacy"
    if not _same_path(root, HOME_DIR):
        return "foreign"
    if health.get("code_version") != _client_code_version():
        return "stale"
    return "ok"


def _process_home(env):
    h = env.get("N3MC_FREE_CODEX_HOME")
    if h:
        return os.path.abspath(os.path.expanduser(h))
    home = env.get("USERPROFILE") if os.name == "nt" else env.get("HOME")
    home = home or env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".n3mc-free-codex")


def _pid_on_port(port):
    if not _PSUTIL_OK:
        return None
    try:
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid:
                return c.pid
    except Exception:  # noqa: BLE001
        return None
    return None


def _is_own_server_process(pid=None, port=None) -> bool:
    """True only when the process is `-m n3memorycore_free_codex.n3memory --run-server` of this data folder."""
    if not _PSUTIL_OK:
        return False
    if not pid and port:
        pid = _pid_on_port(port)
    if not pid:
        return False
    try:
        p = psutil.Process(int(pid))
        cmd = p.cmdline()
        env = p.environ()
    except Exception:  # noqa: BLE001
        return False
    if "n3memorycore_free_codex.n3memory" not in cmd or "--run-server" not in cmd:
        return False
    return _same_path(_process_home(env), HOME_DIR)


def _listening_ports(pid):
    if not _PSUTIL_OK or not pid:
        return set()
    try:
        p = psutil.Process(int(pid))
        conns = p.net_connections(kind="inet") if hasattr(p, "net_connections") else p.connections(kind="inet")
        return {c.laddr.port for c in conns if c.status == psutil.CONN_LISTEN and c.laddr}
    except Exception:  # noqa: BLE001
        return set()


def _read_pid_file():
    """(exists, pid or None, age in seconds)."""
    try:
        st = os.stat(PID_FILE)
    except OSError:
        return False, None, 0.0
    age = time.time() - st.st_mtime
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            text = f.read().strip()
        pid = int(text) if text else None
    except (OSError, ValueError):
        pid = None
    return True, pid, age


def _remove_pid_file_if(pid):
    exists, cur, _ = _read_pid_file()
    if exists and cur == pid:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass


def _wait_port_free(port):
    deadline = time.monotonic() + PORT_FREE_WAIT
    while time.monotonic() < deadline:
        if _health(port) is None:
            return True
        _sleep(PORT_FREE_INTERVAL)
    return _health(port) is None


def _wait_pid_exit(pid, seconds=PORT_FREE_WAIT):
    if not _PSUTIL_OK or not pid:
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if not psutil.pid_exists(int(pid)):
                return
        except Exception:  # noqa: BLE001
            return
        _sleep(PORT_FREE_INTERVAL)


def _stop_stale_server(health, port=None) -> bool:
    """Ask the server to stop (/shutdown). Only a server without /shutdown is terminated, after psutil
    confirms it is ours. Never by the number in the PID file alone."""
    pid = health.get("pid") if isinstance(health, dict) else None
    try:
        if _request_shutdown(port):
            _wait_port_free(port)
            if pid:
                _remove_pid_file_if(pid)
            return True
        return False
    except urllib.error.HTTPError as e:
        if e.code not in (404, 405):
            return False
    except Exception:  # noqa: BLE001
        return False
    if not _is_own_server_process(pid, port):
        return False
    if not pid:
        pid = _pid_on_port(port)
    try:
        p = psutil.Process(int(pid))
        p.terminate()
        try:
            p.wait(5)
        except Exception:  # noqa: BLE001
            p.kill()
    except Exception:  # noqa: BLE001
        return False
    _remove_pid_file_if(pid)
    return True


def _server_cwd():
    """The data folder; for a source checkout run in place, that folder (the child finds the package there)."""
    cwd = os.path.abspath(os.getcwd())
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _same_path(pkg_parent, cwd):
        return cwd
    return os.path.abspath(HOME_DIR)


def _spawn(cmd, **kwargs):
    return subprocess.Popen(cmd, **kwargs)


def _set_foreign(root, port):
    global _FOREIGN_SERVER_ROOT
    _FOREIGN_SERVER_ROOT = root
    _notify("port_conflict",
            f"Port {port} is used by the N3MC server of another folder ({root}). Memories of this folder "
            f"({HOME_DIR}) are saved directly and not searched until the port is free. Give each N3MC "
            "folder its own server_port in its config.json.")


def _server_responded():
    for key in ("stale_server", "port_conflict", "server_start_failed"):
        _clear_notice(key)
    try:
        os.remove(SERVER_START_FAILED)
    except OSError:
        pass


def _pid_status(pid, age):
    if pid is None:
        return "starting" if age < EMPTY_PID_GRACE else "dead"
    if not _PSUTIL_OK:
        return "starting" if age < EMPTY_PID_GRACE else "dead"
    return "starting" if _is_own_server_process(pid) else "dead"


def _wait_for_starting(cfg) -> bool:
    global _NO_SERVER_REASON
    port = _current_port(cfg)
    deadline = time.monotonic() + SERVER_WAIT_SECONDS
    for _ in range(int(SERVER_WAIT_SECONDS / POLL_INTERVAL)):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        h = _health(port, timeout=min(HEALTH_TIMEOUT, left))
        d = _health_decision(h)
        if d in ("ok", "stale"):
            _server_responded()
            return True
        if d == "foreign":
            _set_foreign(h["root"], port)
            return False
        if d == "legacy":
            _set_foreign(LEGACY_ROOT, port)
            return False
        _sleep(POLL_INTERVAL)
    _NO_SERVER_REASON = "the memory server is still starting"
    return False


def _move_from_other_port(pid, port) -> bool:
    moved = False
    for p in sorted(_listening_ports(pid) - {port}):
        h = _health(p)
        if not h or not h.get("root") or not _same_path(h["root"], HOME_DIR):
            continue
        try:
            _request_shutdown(p)
        except Exception:  # noqa: BLE001
            continue
        _wait_pid_exit(pid)
        _remove_pid_file_if(pid)
        moved = True
    return moved


def _no_health_path(cfg) -> bool:
    port = _current_port(cfg)
    exists, pid, age = _read_pid_file()
    if not exists:
        return _start_server(cfg)
    if _pid_status(pid, age) == "dead":
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        return _start_server(cfg)
    if pid and _PSUTIL_OK and _move_from_other_port(pid, port):
        return _start_server(cfg)
    return _wait_for_starting(cfg)


def _truncate_server_log():
    try:
        if os.path.getsize(SERVER_LOG) > SERVER_LOG_MAX:
            with open(SERVER_LOG, "wb"):
                pass
    except OSError:
        pass


def _reserve_pid_file() -> bool:
    try:
        fd = os.open(PID_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return True
    except OSError:
        # FileExistsError, or on Windows a PermissionError for a PID file that is being deleted:
        # another process starts or stops the server, follow "PID file handling"
        return False


def _start_server(cfg) -> bool:
    global _NO_SERVER_REASON
    port = _current_port(cfg)
    try:
        if time.time() - os.path.getmtime(SERVER_START_FAILED) < START_FAILED_COOLDOWN:
            _NO_SERVER_REASON = "the memory server failed to start a few minutes ago"
            return False
    except OSError:
        pass
    _ensure_dirs()
    if not _reserve_pid_file():
        exists, pid, age = _read_pid_file()
        if exists and _pid_status(pid, age) == "dead":
            try:
                os.remove(PID_FILE)
            except OSError:
                pass
            if not _reserve_pid_file():
                return _wait_for_starting(cfg)
        else:
            return _wait_for_starting(cfg)
    _truncate_server_log()
    env = os.environ.copy()
    env["N3MC_FREE_CODEX_HOME"] = os.path.abspath(HOME_DIR)
    env["N3MC_FREE_CODEX_RESERVED_PID"] = "1"
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    log = None
    try:
        log = open(SERVER_LOG, "ab")
        proc = _spawn(
            [*python_cmd(), "-m", "n3memorycore_free_codex.n3memory", "--run-server"],
            stderr=log, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            cwd=_server_cwd(), env=env, **kwargs,
        )
    except Exception as e:  # noqa: BLE001
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        _err(f"N3MC: the memory server could not be started ({type(e).__name__}: {e})")
        _NO_SERVER_REASON = f"the memory server could not be started ({type(e).__name__})"
        return False
    finally:
        if log is not None:
            try:
                log.close()
            except Exception:  # noqa: BLE001
                pass
    try:
        with open(PID_FILE, "r+", encoding="utf-8") as f:
            if not f.read().strip():
                f.seek(0)
                f.write(str(proc.pid))
    except OSError:
        pass
    deadline = time.monotonic() + SERVER_WAIT_SECONDS
    for _ in range(int(SERVER_WAIT_SECONDS / POLL_INTERVAL)):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        rc = proc.poll()
        if rc is not None:
            _notify("server_start_failed", f"The N3MC memory server could not start (exit code {rc}). "
                                           f"See {SERVER_LOG} for the reason.")
            try:
                with open(SERVER_START_FAILED, "w", encoding="utf-8") as f:
                    f.write(_now_ts())
            except OSError:
                pass
            _remove_pid_file_if(proc.pid)
            _NO_SERVER_REASON = f"the memory server could not start (exit code {rc})"
            return False
        h = _health(port, timeout=min(HEALTH_TIMEOUT, left))
        d = _health_decision(h)
        if d in ("ok", "stale"):
            _server_responded()
            return True
        if d == "foreign":
            _set_foreign(h["root"], port)
            return False
        if d == "legacy":
            _set_foreign(LEGACY_ROOT, port)
            return False
        _sleep(POLL_INTERVAL)
    _NO_SERVER_REASON = "the memory server is still starting"
    return False


def ensure_server(cfg=None) -> bool:
    """True when this folder's server can be used; False means: go on without the server."""
    global _FOREIGN_SERVER_ROOT, _NO_SERVER_REASON
    cfg = cfg or _CFG or _load_config()
    _FOREIGN_SERVER_ROOT = None
    _NO_SERVER_REASON = None
    port = _current_port(cfg)
    h = _health(port)
    d = _health_decision(h)
    if d == "ok":
        _server_responded()
        return True
    if d == "stale":
        if _stop_stale_server(h, port):
            return _start_server(cfg)
        # Another command may have stopped the server first (its /shutdown came before ours): that is
        # no server, not a server that cannot be stopped.
        h = _health(port)
        d = _health_decision(h)
        if d == "none":
            return _no_health_path(cfg)
        if d == "ok":
            _server_responded()
            return True
        if d == "foreign":
            _set_foreign(h["root"], port)
            return False
        if d == "legacy":
            _set_foreign(LEGACY_ROOT, port)
            return False
        _notify("stale_server", "An old N3MC memory server could not be stopped. Another N3MC folder may use "
                                f"the same server_port ({port}). Check server_port in the config.json of each "
                                "folder and restart the server by hand.")
        return True  # our own old server: same DB, keep using it
    if d == "foreign":
        _set_foreign(h["root"], port)
        return False
    if d == "legacy":
        if _is_own_server_process(h.get("pid"), port) and _stop_stale_server(h, port):
            return _start_server(cfg)
        _set_foreign(LEGACY_ROOT, port)
        return False
    return _no_health_path(cfg)


def _ensure_server_for_save(cfg) -> bool:
    """Let standalone capture proceed to SQLite when server setup fails."""
    global _NO_SERVER_REASON
    try:
        return ensure_server(cfg)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        _NO_SERVER_REASON = f"could not prepare the local memory server ({type(e).__name__})"
        _err(f"N3MC: {_NO_SERVER_REASON}; trying direct save")
        return False


# ---------------------------------------------------------------------------
# DB with corruption handling
# ---------------------------------------------------------------------------

def _is_corruption_error(e) -> bool:
    if not isinstance(e, sqlite3.DatabaseError) or isinstance(e, sqlite3.OperationalError):
        return False
    msg = str(e).lower()
    return "file is not a database" in msg or "malformed" in msg


_SIDECARS = ("-wal", "-shm")


def _make_holds():
    holds = []
    for suf in _SIDECARS:
        side = DB_PATH + suf
        hold = side + ".n3mc-hold"
        if not os.path.exists(side):
            continue
        if os.path.exists(hold):
            # Made by another opening of the DB at the same moment; it can be a hard link to the
            # live sidecar, so writing into it would overwrite the live -wal / -shm.
            holds.append(hold)
            continue
        try:
            try:
                os.link(side, hold)
            except FileExistsError:
                pass
            except OSError:
                tmp = f"{hold}.{os.getpid()}.{threading.get_ident()}.tmp"
                try:
                    # Ordinary open(), not shutil.copy2: on Windows copy2 uses the OS file-copy
                    # call, and while it runs another connection cannot open the live -shm for
                    # writing ("attempt to write a readonly database").
                    with open(side, "rb") as src, open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.replace(tmp, hold)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
            holds.append(hold)
        except OSError:
            pass
    return holds


def _drop_holds():
    if os.path.exists(_pending_path()):
        return  # a setting-aside that did not finish still needs the held sidecars
    for suf in _SIDECARS:
        try:
            os.remove(DB_PATH + suf + ".n3mc-hold")
        except OSError:
            pass


class QuarantineIncomplete(OSError):
    """The corrupt DB was moved aside but one of its -wal / -shm files was not: no new DB may be
    opened under the same name until it is (it would replay the old WAL)."""


def _pending_path():
    return DB_PATH + ".quarantine-pending"


def _write_pending(backup):
    path = _pending_path()
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"backup": backup}, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _move_sidecars(backup):
    """Move each -wal / -shm (else its held copy) next to the backup. Returns [(source, target, error)]."""
    failed = []
    for suf in _SIDECARS:
        side = DB_PATH + suf
        hold = side + ".n3mc-hold"
        target = backup + suf
        if os.path.exists(target) and not os.path.exists(side):
            continue  # A previous attempt moved the live sidecar. Its hold may be older.
        src = side if os.path.exists(side) else hold if os.path.exists(hold) else None
        if src is None:
            continue
        try:
            os.replace(src, target)
        except OSError as e:
            failed.append((src, target, e))
    return failed


def _finish_quarantine(backup):
    """Move the sidecars next to `backup`; on success forget the pending state, drop the holds and
    give the db_corrupt notice. A failure keeps everything and raises QuarantineIncomplete."""
    failed = _move_sidecars(backup)
    if failed:
        moves = "; ".join(f"{src} -> {target} ({type(e).__name__}: {e})" for src, target, e in failed)
        msg = (f"The memory DB failed its integrity check and was moved to {backup}, but its WAL files could not "
               f"be moved next to it: {moves}. Nothing is saved until they are moved: close any program that "
               f"holds them (N3MC tries again on the next save), or move each file to the path after the arrow "
               f"by hand. Do not delete them: they may hold the most recent records.")
        _notify("db_quarantine_incomplete", msg)
        raise QuarantineIncomplete(msg)
    try:
        os.remove(_pending_path())
    except FileNotFoundError:
        pass
    _drop_holds()
    _clear_notice("db_quarantine_incomplete")
    _err(f"N3MC: the memory DB failed its integrity check and was set aside as {backup}. A new empty DB "
         f"is in use. To recover records: sqlite3 {backup} .recover | sqlite3 recovered.db "
         "(rename the -wal / -shm files next to it first).")
    _notify("db_corrupt", f"The memory DB failed its integrity check and was set aside as {backup}. A new empty "
                          f"DB is in use. To recover records: sqlite3 {backup} .recover | sqlite3 recovered.db")
    return backup


def _resume_quarantine():
    """A setting-aside that stopped half-way (the pending file exists): finish it before the DB is opened."""
    path = _pending_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            backup = json.load(f)["backup"]
        if not isinstance(backup, str) or not re.fullmatch(
            re.escape(DB_PATH) + r"\.corrupt-\d{14}(?:-\d+)?\.bak", backup
        ):
            raise ValueError("invalid backup path")
    except (OSError, ValueError, KeyError, TypeError) as e:
        msg = (f"{path} cannot be read ({type(e).__name__}), so the memory DB is not opened. Move any "
               f"{DB_PATH}-wal / -shm next to the newest {DB_PATH}.corrupt-*.bak with the same suffix, then "
               f"delete {path}.")
        _notify("db_quarantine_incomplete", msg)
        raise QuarantineIncomplete(msg) from e
    if not os.path.exists(backup):
        try:
            os.replace(DB_PATH, backup)
        except OSError as e:
            msg = f"Cannot move the memory DB from {DB_PATH} to {backup}. The quarantine will be retried."
            _notify("db_quarantine_incomplete", msg)
            raise QuarantineIncomplete(msg) from e
    _finish_quarantine(backup)


def _quarantine_db():
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    base = f"{DB_PATH}.corrupt-{stamp}"
    backup = base + ".bak"
    n = 2
    while os.path.exists(backup):
        backup = f"{base}-{n}.bak"
        n += 1
    # the pending file first: if the sidecars cannot follow the main file, a later opening (this or
    # another process) knows which backup they belong to and finishes the move
    _write_pending(backup)
    try:
        os.replace(DB_PATH, backup)
    except OSError:
        try:
            os.remove(_pending_path())
        except OSError:
            pass
        raise
    return _finish_quarantine(backup)


def _connect_checked(pragma=None):
    """Open DB_PATH, run PRAGMA integrity_check / quick_check, set a corrupt DB aside, return the connection."""
    _ensure_dirs()
    _resume_quarantine()
    _make_holds()
    try:
        try:
            conn = get_connection(DB_PATH)
            if pragma:
                rows = conn.execute(f"PRAGMA {pragma}").fetchall()
                if not rows or str(rows[0][0]).lower() != "ok":
                    conn.close()
                    _quarantine_db()
                    conn = get_connection(DB_PATH)
        except sqlite3.DatabaseError as e:
            if not _is_corruption_error(e):
                raise
            try:
                conn.close()  # noqa: F821 - may not exist
            except Exception:  # noqa: BLE001
                pass
            _quarantine_db()
            conn = get_connection(DB_PATH)
        init_db(conn)
        return conn
    finally:
        _drop_holds()


def _open_db():
    _resume_quarantine()
    conn = get_connection(DB_PATH)
    init_db(conn)
    return conn


# ---------------------------------------------------------------------------
# Repair, meta and --reembed
# ---------------------------------------------------------------------------

def _check_model_meta(conn, cfg):
    model = cfg["embed_model"]
    recorded = get_meta(conn, "embed_model")
    if recorded is None:
        has_vec = conn.execute("SELECT 1 FROM memories_vec LIMIT 1").fetchone() is not None
        recorded = model
        if has_vec:
            try:
                with open(_mem("vec_model.txt"), "r", encoding="utf-8") as f:
                    txt = f.read().strip()
                if txt:
                    recorded = txt
            except OSError:
                pass
        set_meta(conn, "embed_model", recorded, commit=False)
        set_meta(conn, "embed_dim", vec_table_dim(conn), commit=False)
        set_meta(conn, "embed_model_at", _now_ts(), commit=False)
        conn.commit()
    elif get_meta(conn, "embed_dim") is None:
        set_meta(conn, "embed_dim", vec_table_dim(conn))
    if recorded != model:
        n = count_memories(conn)
        _notify("embed_model_mismatch",
                f"The stored vectors were made with {recorded}, but config.json sets embed_model to {model}. "
                f"Search quality is degraded until they are re-made: run n3mc-free-codex --reembed (it re-embeds all {n} "
                f"records with {model}), or set embed_model back to {recorded}.")
    else:
        _clear_notice("embed_model_mismatch")


def _fts_rows(conn, rowid):
    a = conn.execute("SELECT content FROM memories_fts WHERE rowid = ?", (rowid,)).fetchone()
    b = conn.execute("SELECT content FROM memories_fts_bi WHERE rowid = ?", (rowid,)).fetchone()
    return (a[0] if a else None), (b[0] if b else None)


def run_repair(conn, cfg, max_records=None, errors=None) -> int:
    """One-time FTS migrations and repair of records missing from memories_vec / memories_fts.
    Returns the number of records actually changed. A batch whose write fails is rolled back and the
    repair stops; the error is appended to `errors` (batches already committed stay)."""
    count = 0
    budget = max_records if max_records else None

    def take():
        return REPAIR_BATCH if budget is None else min(REPAIR_BATCH, budget)

    _check_model_meta(conn, cfg)

    # 1. FTS punctuation cleaning (keyset pagination, resumable)
    if get_meta(conn, "fts_punct_cleaned") is None:
        cursor = int(get_meta(conn, "fts_punct_cursor") or 0)
        while take() > 0:
            rows = conn.execute("SELECT rowid, content FROM memories WHERE rowid > ? ORDER BY rowid LIMIT ?",
                                (cursor, take())).fetchall()
            if not rows:
                set_meta(conn, "fts_punct_cleaned", "1", commit=False)
                delete_meta(conn, "fts_punct_cursor", commit=False)
                conn.commit()
                break
            for rowid, content in rows:
                cur = conn.execute("SELECT content FROM memories_fts WHERE rowid = ?", (rowid,)).fetchone()
                if cur is not None and _FTS_PUNCT_RE.search(cur[0] or ""):
                    conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (rowid,))
                    conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?)",
                                 (rowid, strip_fts_punctuation(fts_index_text(content))))
                    count += 1
            cursor = rows[-1][0]
            set_meta(conn, "fts_punct_cursor", cursor, commit=False)
            conn.commit()
            if budget is not None:
                budget -= len(rows)

    # 2. bigram index for rows saved before the table existed (shares max_records with the other steps)
    if get_meta(conn, "fts_bigram") is None:
        while take() > 0:
            rows = conn.execute("SELECT rowid, content FROM memories WHERE rowid NOT IN "
                                "(SELECT rowid FROM memories_fts_bi) ORDER BY rowid LIMIT ?",
                                (take(),)).fetchall()
            if not rows:
                set_meta(conn, "fts_bigram", "1")
                break
            for rowid, content in rows:
                # Recheck under SQLite's write lock in case another repair already inserted it.
                inserted = conn.execute(
                    "INSERT INTO memories_fts_bi(rowid, content) SELECT ?, ? "
                    "WHERE NOT EXISTS (SELECT 1 FROM memories_fts_bi WHERE rowid = ?)",
                    (rowid, bigram_text(fts_index_text(content)), rowid),
                )
                count += inserted.rowcount
            conn.commit()
            if budget is not None:
                budget -= len(rows)

    # 3. rebuild the FTS text when the rules changed
    if get_meta(conn, "fts_text_rules") != FTS_TEXT_RULES:
        cursor = int(get_meta(conn, "fts_text_cursor") or 0)
        while take() > 0:
            rows = conn.execute("SELECT rowid, content FROM memories WHERE rowid > ? ORDER BY rowid LIMIT ?",
                                (cursor, take())).fetchall()
            if not rows:
                set_meta(conn, "fts_text_rules", FTS_TEXT_RULES, commit=False)
                delete_meta(conn, "fts_text_cursor", commit=False)
                conn.commit()
                break
            for rowid, content in rows:
                idx = fts_index_text(content)
                want_tri, want_bi = strip_fts_punctuation(idx), bigram_text(idx)
                have_tri, have_bi = _fts_rows(conn, rowid)
                if have_tri != want_tri or have_bi != want_bi:
                    conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (rowid,))
                    conn.execute("DELETE FROM memories_fts_bi WHERE rowid = ?", (rowid,))
                    conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?)", (rowid, want_tri))
                    conn.execute("INSERT INTO memories_fts_bi(rowid, content) VALUES (?, ?)", (rowid, want_bi))
                    count += 1
            cursor = rows[-1][0]
            set_meta(conn, "fts_text_cursor", cursor, commit=False)
            conn.commit()
            if budget is not None:
                budget -= len(rows)

    # 4. records missing from memories_vec or memories_fts (OFFSET 0, batches of 200)
    while take() > 0:
        rows = find_unindexed_memories(conn, take())
        if not rows:
            break
        if conn.in_transaction:
            conn.commit()
        embeddings = {}
        for r in rows:  # outside any write transaction
            if not r["has_vec"]:
                try:
                    embeddings[r["rowid"]] = embed_passage(r["content"])
                except Exception:  # noqa: BLE001
                    embeddings[r["rowid"]] = None
        changed = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            for r in rows:
                cur = conn.execute("SELECT id, content FROM memories WHERE rowid = ?", (r["rowid"],)).fetchone()
                if not cur or (cur[0] != r["id"] or cur[1] != r["content"]):
                    continue
                rowid, content = r["rowid"], cur[1]
                touched = False
                idx = fts_index_text(content)
                if conn.execute("SELECT 1 FROM memories_fts WHERE rowid = ?", (rowid,)).fetchone() is None:
                    conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?)",
                                 (rowid, strip_fts_punctuation(idx)))
                    touched = True
                if conn.execute("SELECT 1 FROM memories_fts_bi WHERE rowid = ?", (rowid,)).fetchone() is None:
                    conn.execute("INSERT INTO memories_fts_bi(rowid, content) VALUES (?, ?)",
                                 (rowid, bigram_text(idx)))
                    touched = True
                emb = embeddings.get(rowid)
                if emb is not None and conn.execute("SELECT 1 FROM memories_vec WHERE rowid = ?",
                                                    (rowid,)).fetchone() is None:
                    conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)",
                                 (rowid, serialize_vector(emb)))
                    touched = True
                if touched:
                    changed += 1
            conn.commit()
        except Exception as e:  # noqa: BLE001
            conn.rollback()
            _err(f"N3MC: repair stopped ({type(e).__name__}: {e})")
            if errors is not None:
                errors.append(f"{type(e).__name__}: {e}")
            break
        count += changed
        if budget is not None:
            budget -= len(rows)
        if changed == 0:
            break
    return count


def cmd_reembed() -> int:
    cfg = _load_config()
    model = cfg["embed_model"]
    if _connected_target(cfg):
        _err("N3MC: --reembed is available in standalone mode only")
        return 1
    set_embed_model(model)
    conn = _connect_checked(None)
    try:
        dim = vec_table_dim(conn)
        try:
            probe = embed_passage("dimension check", name=model)
        except Exception as e:  # noqa: BLE001
            _err(f"N3MC: --reembed: the model {model} could not be loaded ({type(e).__name__}: {e})")
            return 1
        if len(probe) != dim:
            _err(f"N3MC: --reembed: {model} makes {len(probe)}-dimensional vectors but memories_vec has {dim}; "
                 "a different dimension needs the manual procedure in §3 \"Embeddings\".")
            return 1
        resuming = get_meta(conn, "reembed_model") == model
        raw_cursor = get_meta(conn, "reembed_cursor") if resuming else None
        if raw_cursor is not None and (not isinstance(raw_cursor, str)
                                       or not re.fullmatch(r"[0-9]+", raw_cursor)
                                       or len(raw_cursor) > 19 or int(raw_cursor) > 2**63 - 1):
            _err("N3MC: --reembed: invalid resume metadata")
            return 1
        cursor = int(raw_cursor or 0)
        if raw_cursor is not None and conn.execute(
                "SELECT 1 FROM memories WHERE rowid = ?", (cursor,)).fetchone() is None:
            _err("N3MC: --reembed: invalid resume metadata (resume row is missing)")
            return 1
        _, pid, _ = _read_pid_file()
        ports = {_current_port(cfg)} | _listening_ports(pid)
        for port in sorted(ports):
            h = _health(port)
            if not h or not h.get("root") or not _same_path(h["root"], HOME_DIR):
                continue
            try:
                stopped = bool(_request_shutdown(port)) and _wait_port_free(port)
            except Exception:  # noqa: BLE001
                stopped = False
            if not stopped:
                # refused, or still running after the wait; another call may have stopped it first
                h = _health(port)
                if h and h.get("root") and _same_path(h["root"], HOME_DIR):
                    _err("N3MC: --reembed: the memory server of this folder could not be stopped, so nothing was "
                         "changed (it would go on saving with the old model). Stop it (see Uninstall in the "
                         "README) and run --reembed again.")
                    return 1
        if not resuming:
            set_meta(conn, "reembed_model", model, commit=False)
            delete_meta(conn, "reembed_cursor", commit=False)
            conn.commit()
        total = count_memories(conn)
        done = conn.execute("SELECT COUNT(*) FROM memories WHERE rowid <= ?", (cursor,)).fetchone()[0]
        while True:
            rows = conn.execute("SELECT rowid, content FROM memories WHERE rowid > ? ORDER BY rowid LIMIT ?",
                                (cursor, REPAIR_BATCH)).fetchall()
            if not rows:
                break
            try:
                vecs = [embed_passage(content, name=model) for _, content in rows]
            except Exception as e:  # noqa: BLE001
                _err(f"N3MC: --reembed: embedding failed after {done} / {total} records ({type(e).__name__}: {e})")
                return 1
            if conn.in_transaction:
                conn.commit()
            try:
                for (rowid, _), vec in zip(rows, vecs):
                    conn.execute("DELETE FROM memories_vec WHERE rowid = ?", (rowid,))
                    conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)",
                                 (rowid, serialize_vector(vec)))
                cursor = rows[-1][0]
                set_meta(conn, "reembed_cursor", cursor, commit=False)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            done += len(rows)
            _err(f"Re-embedded {done} / {total}")
        set_meta(conn, "embed_model", model, commit=False)
        set_meta(conn, "embed_dim", dim, commit=False)
        set_meta(conn, "embed_model_at", _now_ts(), commit=False)
        delete_meta(conn, "reembed_model", commit=False)
        delete_meta(conn, "reembed_cursor", commit=False)
        conn.commit()
        _clear_notice("embed_model_mismatch")
        print(f"Re-embedded {total} record(s) with {model}.")
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Time bounds (--since / --until)
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?)?"
                      r"(Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?$")


def _astimezone_utc(dt):
    return dt.astimezone(timezone.utc)


def _parse_time_bound(value, is_until=False):
    """A date or ISO 8601 date-time (local time unless it has an offset) -> UTC string as stored."""
    s = (value or "").strip()
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError(value)
    date_only = m.group(4) is None
    try:
        if date_only:
            if m.group(8):
                raise ValueError(value)
            d = _datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            t = _datetime.time(23, 59, 59, 999999) if is_until else _datetime.time(0, 0, 0)
            dt = datetime.combine(d, t)
        else:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        raise ValueError(value)
    try:
        if dt.tzinfo is None:
            try:
                utc = _astimezone_utc(dt)
            except (OSError, OverflowError, ValueError):
                utc = dt.replace(tzinfo=timezone.utc)  # the local zone cannot be applied: read as UTC
        else:
            utc = dt.astimezone(timezone.utc)
    except (OverflowError, ValueError, OSError):
        return MIN_TS if dt.year <= 1 else MAX_TS
    return utc.isoformat(timespec="microseconds")


def _parse_bounds(since, until):
    """(since, until) as UTC strings; raises ValueError with the message to print."""
    s = u = None
    if since is not None:
        try:
            s = _parse_time_bound(since, False)
        except ValueError:
            raise ValueError(f"--since: cannot read '{since}' (use 2026-11-13 or 2026-11-13T09:00)")
    if until is not None:
        try:
            u = _parse_time_bound(until, True)
        except ValueError:
            raise ValueError(f"--until: cannot read '{until}' (use 2026-11-13 or 2026-11-13T09:00)")
    if s and u and s > u:
        raise ValueError("--since is later than --until")
    return s, u


# ---------------------------------------------------------------------------
# FastAPI server
# ---------------------------------------------------------------------------

_SERVER_STATE = {"cfg": None, "code_version": None, "port": None, "session_id": str(uuid.uuid4()),
                 "uvicorn": None}


def _server_cfg():
    if _SERVER_STATE["cfg"] is None:
        cfg = _load_config()
        _SERVER_STATE["cfg"] = cfg
        _SERVER_STATE["code_version"] = compute_code_version(_CONFIG_RAW)
        _SERVER_STATE["port"] = int(cfg["server_port"])
    return _SERVER_STATE["cfg"]


def _server_port():
    if _SERVER_STATE["port"] is None:
        _server_cfg()
    return _SERVER_STATE["port"]


@asynccontextmanager
async def lifespan(app_: FastAPI):
    cfg = _server_cfg()
    set_embed_model(cfg["embed_model"])
    try:
        _connect_checked("integrity_check").close()
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: the DB check failed ({type(e).__name__}: {e})")
    try:
        _processor.get_model()
    except Exception as e:  # noqa: BLE001
        _err(f"N3MC: the embedding model is not available; saving without vectors ({type(e).__name__}: {e})")
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def _local_only(request: Request, call_next):
    if "origin" in request.headers:
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    port = _server_port()
    host = request.headers.get("host", "")
    if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    return await call_next(request)


@app.exception_handler(Exception)
async def _on_error(request: Request, exc: Exception):
    return JSONResponse({"status": "error", "message": f"{type(exc).__name__}: {exc}"}, status_code=500)


class BufferRequest(BaseModel):
    content: str
    agent_name: Optional[str] = None
    local_id: Optional[str] = None
    session_id: Optional[str] = None
    turn_id: Optional[str] = None


class SearchRequest(BaseModel):
    query: str
    session_id: Optional[str] = None
    since: Optional[str] = None
    until: Optional[str] = None


class RepairRequest(BaseModel):
    max_records: Optional[int] = None


class ShutdownRequest(BaseModel):
    root: str


@app.get("/health")
def api_health():
    _server_cfg()
    return {"status": "ok", "root": os.path.abspath(HOME_DIR), "code_version": _SERVER_STATE["code_version"],
            "pid": os.getpid()}


@app.post("/buffer")
def api_buffer(req: BufferRequest):
    cfg = _server_cfg()
    content = purify_text(sanitize_surrogates(req.content or ""))
    if not content.strip():
        return {"status": "skipped", "count": 0, "reason": "empty"}
    conn = _open_db()
    try:
        if check_exact_duplicate(conn, content, turn_id=req.turn_id):
            _clear_notice("save_failed")
            return {"status": "skipped", "count": 0, "reason": "exact_duplicate"}
        try:
            emb = embed_passage(content)
        except Exception as e:  # noqa: BLE001
            _err(f"N3MC: saved without a vector ({type(e).__name__}: {e}); --repair adds it later")
            emb = None
        before = count_memories(conn)
        rowid = insert_memory_once(
            conn, _new_id(), content, _now_ts(), cfg["owner_id"], turn_id=req.turn_id,
            local_id=req.local_id or cfg["local_id"], agent_name=req.agent_name,
            session_id=req.session_id or _SERVER_STATE["session_id"], embedding=emb)
        if rowid is None:
            _clear_notice("save_failed")
            return {"status": "skipped", "count": 0, "reason": "exact_duplicate"}
        if count_memories(conn) <= before:
            return {"status": "error", "message": "record count did not change after INSERT"}
        _clear_notice("save_failed")
        return {"status": "ok", "count": 1}
    finally:
        conn.close()


@app.post("/search")
def api_search(req: SearchRequest):
    cfg = _server_cfg()
    try:
        since, until = _parse_bounds(req.since, req.until)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    query = sanitize_surrogates(req.query or "")[: int(cfg["search_query_max_chars"])]
    conn = _open_db()
    try:
        return hybrid_search(conn, query, cfg, session_id=req.session_id or _SERVER_STATE["session_id"],
                             since=since, until=until)
    finally:
        conn.close()


@app.post("/repair")
def api_repair(req: Optional[RepairRequest] = None):
    cfg = _server_cfg()
    conn = _open_db()
    errors = []
    try:
        n = run_repair(conn, cfg, max_records=(req.max_records if req else None), errors=errors)
    finally:
        conn.close()
    if errors:
        raise HTTPException(status_code=500, detail=f"repair stopped after {n} record(s): {errors[0]}")
    return {"status": "ok", "count": n}


@app.get("/list")
def api_list():
    conn = _open_db()
    try:
        rows = get_all_memories(conn)
    finally:
        conn.close()
    return {"records": [{"id": r["id"], "content": r["content"], "timestamp": r["timestamp"],
                         "agent_name": r["agent_name"]} for r in rows], "total": len(rows)}


def _exit_server():
    srv = _SERVER_STATE.get("uvicorn")
    _remove_pid_file_if(os.getpid())
    if srv is not None:
        srv.should_exit = True


@app.post("/shutdown")
def api_shutdown(req: ShutdownRequest):
    if not _same_path(req.root, HOME_DIR):
        raise HTTPException(status_code=403, detail="root mismatch")
    threading.Timer(0.3, _exit_server).start()
    return {"status": "ok"}


@app.delete("/delete/{memory_id}")
def api_delete(memory_id: str):
    return JSONResponse({"detail": "Pro feature"}, status_code=403)


@app.post("/gc")
def api_gc():
    return JSONResponse({"detail": "Pro feature"}, status_code=403)


@app.post("/import")
def api_import():
    return JSONResponse({"detail": "Pro feature"}, status_code=403)


def run_server():
    cfg = _load_config()
    _SERVER_STATE["cfg"] = cfg
    _SERVER_STATE["code_version"] = compute_code_version(_CONFIG_RAW)
    _SERVER_STATE["port"] = int(cfg["server_port"])
    if cfg["bind_host"] != "127.0.0.1":
        _err(f"N3MC: WARNING: bind_host is {cfg['bind_host']}. The server API has no authentication; "
             "use the default 127.0.0.1.")
    _ensure_dirs()
    if _health(_current_port(cfg)):
        _err("N3MC: the configured port already has a memory server")
        return 1
    reserved = os.environ.pop("N3MC_FREE_CODEX_RESERVED_PID", "") == "1"
    try:
        if reserved:
            if not os.path.isfile(PID_FILE):
                raise FileNotFoundError(PID_FILE)
            with open(PID_FILE, "r+", encoding="utf-8") as f:
                current = f.read().strip()
                if current and current not in (str(os.getpid()), str(os.getppid())):
                    raise FileExistsError(PID_FILE)
                f.seek(0)
                f.write(str(os.getpid()))
                f.truncate()
        else:
            with open(PID_FILE, "x", encoding="utf-8") as f:
                f.write(str(os.getpid()))
    except OSError as e:
        _err(f"N3MC: unable to reserve the server PID file ({e})")
        return 1
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host=cfg["bind_host"], port=int(cfg["server_port"]),
                                           log_level="error"))
    _SERVER_STATE["uvicorn"] = server
    try:
        server.run()
    finally:
        _remove_pid_file_if(os.getpid())
    return 0


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

FATAL_WARNING = "⚠️ Physical save failed. Current memories may be lost."


def _buffer_direct(content, cfg, agent_name=None, session_id=None, turn_id=None, local_id=None):
    """Save without the server (no vector; --repair adds it later). Returns 'ok', 'skipped' or 'error'."""
    global _QUICK_CHECK_DONE
    try:
        content = purify_text(content)
        if not content.strip():
            return "skipped"
        pragma = None if _QUICK_CHECK_DONE else "quick_check"
        _QUICK_CHECK_DONE = True
        conn = _connect_checked(pragma)
        try:
            before = count_memories(conn)
            rowid = insert_memory_once(conn, _new_id(), content, _now_ts(), cfg["owner_id"], turn_id=turn_id,
                                       local_id=local_id or cfg["local_id"], agent_name=agent_name,
                                       session_id=session_id or _CLI_SESSION_ID, embedding=None)
            if rowid is None:
                _clear_notice("save_failed")
                return "skipped"
            if count_memories(conn) <= before:
                raise RuntimeError("record count did not change after INSERT")
        finally:
            conn.close()
        _clear_notice("save_failed")
        return "ok"
    except Exception as e:  # noqa: BLE001
        _err(f"{FATAL_WARNING} ({type(e).__name__}: {e})")
        _notify("save_failed", f"A record could not be saved ({type(e).__name__}: {e}). Current memories may "
                               "be lost; if it happens again, check that no other program holds the memory database.")
        return "error"


def _list_line(r):
    fields = (r["id"], r["timestamp"], r["agent_name"] if r["agent_name"] is not None else "-", r["content"][:80])
    return "\t".join(str(x).translate(str.maketrans("\r\n\t", "   ")) for x in fields)


def _open_existing_db():
    if not os.path.exists(DB_PATH):
        _err(f"No DB found at {DB_PATH}")
        return None
    return _connect_checked(None)





def _connected_target(cfg):
    port, root = cfg["connect_server_port"], cfg["connect_server_root"]
    if (port is None) != (root is None):
        _notify("connection_incomplete", "Set both connect_server_port and connect_server_root to use connected mode.")
    else:
        _clear_notice("connection_incomplete")
    return (port, root) if port is not None and root is not None else None


def _target_post(target, path, body):
    port, root = target
    health = _health(port)
    if not health or not isinstance(health.get("root"), str) or not _same_path(root, health["root"]):
        raise ConnectionError("the configured memory server root could not be verified")
    return _post(path, body, port=port)


def _save_record(content, cfg, server_ok, agent_name=None, session_id=None, turn_id=None,
                 *, target=None, project=None, fallback=True):
    body = {"content": content, "agent_name": agent_name, "session_id": session_id, "turn_id": turn_id}
    if target:
        body["local_id"] = cfg["local_id"]
        if project is not None:
            body["project"] = project
    if target or (server_ok and _FOREIGN_SERVER_ROOT is None):
        try:
            result = _target_post(target, "/buffer", body) if target else _post("/buffer", body)
            status = result.get("status")
            count = result.get("count")
            if type(count) is int and (status == "ok" and count == 1 or status == "skipped" and count == 0):
                _clear_notice("save_failed")
                return status, result.get("reason") if status == "skipped" else None
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            pass
    if target:
        _err("N3MC: could not save to the verified connected memory server")
        return "error", None
    if not fallback:
        return "error", None
    status = _buffer_direct(content, cfg, agent_name=agent_name, session_id=session_id, turn_id=turn_id)
    return status, "exact_duplicate" if status == "skipped" else None


def _valid_search_hit(row):
    if not isinstance(row, dict) or not isinstance(row.get("content"), str):
        return False
    score = row.get("score")
    try:
        return (isinstance(row.get("timestamp"), str)
                and type(score) in (int, float) and math.isfinite(score))
    except OverflowError:
        return False


def _search_exchanges(response):
    pairs, omitted = {}, {}
    incomplete = response.get("pairs_incomplete") is True
    source_pairs = response.get("pairs")
    if isinstance(source_pairs, dict):
        for turn, chunks in source_pairs.items():
            if not isinstance(chunks, list):
                incomplete = True
                continue
            valid = [chunk for chunk in chunks if isinstance(chunk, dict)
                     and isinstance(chunk.get("content"), str)]
            incomplete |= len(valid) != len(chunks)
            if valid:
                pairs[turn] = valid
    elif source_pairs is not None:
        incomplete = True

    source_omitted = response.get("pairs_omitted")
    if isinstance(source_omitted, dict):
        for turn, count in source_omitted.items():
            if type(count) is not int or count < 0:
                incomplete = True
            elif count:
                omitted[turn] = count
    elif source_omitted is not None:
        incomplete = True
    return pairs, omitted, incomplete


def _search_output(query, cfg, server_ok, session_id=None, since=None, until=None, *, target=None):
    notices = _take_notices()
    if not query.strip():
        return render_placeholder(NO_RESULTS, notices)
    if target or (server_ok and _FOREIGN_SERVER_ROOT is None):
        try:
            body = {"query": query, "session_id": session_id, "since": since, "until": until}
            result = _target_post(target, "/search", body) if target else _post("/search", body)
            if not isinstance(result, dict) or not isinstance(result.get("results"), list):
                raise ValueError("invalid search response")
            hits = [row for row in result["results"] if _valid_search_hit(row)]
            if len(hits) != len(result["results"]):
                notices.append("Some ranked search results could not be displayed.")
                if not hits:
                    raise ValueError("no valid ranked search results")
            pairs, omitted, incomplete = _search_exchanges(result)
            renderable = {**result, "results": hits, "pairs": pairs, "pairs_omitted": omitted,
                          "pairs_incomplete": incomplete}
            return sanitize_surrogates(render_memory_context(
                query, renderable, notices, cfg["pair_dedupe_enabled"], connected=bool(target)))
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
            pass
    reason = "the connected memory server could not be queried" if target else (_NO_SERVER_REASON or "server unavailable")
    return render_placeholder(f"_(memory search unavailable: {reason})_", notices)


def _hook_repair():
    try:
        result = _post("/repair", {"max_records": HOOK_REPAIR_MAX}, timeout=8)
        if result.get("status") == "ok" and result.get("count"):
            _err(f"N3MC: Repaired {result['count']} record(s)")
    except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
        _err(f"N3MC: pre-search repair could not finish ({type(e).__name__})")


@contextlib.contextmanager
def _audit_guard():
    _ensure_dirs()
    lock = _mem("audit.lock")
    stop = time.monotonic() + BUSY_AUDIT_SECONDS
    while True:
        try:
            with open(lock, "xb"):
                pass
            break
        except FileExistsError:
            try:
                if time.time() - os.stat(lock).st_mtime > AUDIT_LOCK_MAX_AGE:
                    os.unlink(lock)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= stop:
                raise TimeoutError("the audit lock is busy")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.unlink(lock)


BUSY_AUDIT_SECONDS = 10
AUDIT_LOCK_MAX_AGE = 60


def _rotate_audit():
    try:
        if os.path.getsize(AUDIT_LOG) > AUDIT_ROTATE_BYTES:
            os.replace(AUDIT_LOG, AUDIT_LOG + ".1")
    except FileNotFoundError:
        pass


def _prune_audit_receipts(cutoff):
    receipts = pathlib.Path(MEMORY_DIR) / "audit_seen"
    if not receipts.is_dir():
        return
    for shard in receipts.iterdir():
        if not re.fullmatch(r"[0-9a-f]{2}", shard.name) or shard.is_symlink() or not shard.is_dir():
            continue
        for receipt in shard.iterdir():
            if not re.fullmatch(r"[0-9a-f]{62}", receipt.name) or receipt.is_symlink():
                continue
            try:
                if receipt.is_file() and receipt.stat().st_mtime < cutoff:
                    receipt.unlink(missing_ok=True)
            except FileNotFoundError:
                pass


def _prune_exclusion_markers(cutoff):
    for marker in pathlib.Path(MEMORY_DIR).glob("skip_*"):
        if not re.fullmatch(r"skip_[0-9a-f]{64}", marker.name) or marker.is_symlink():
            continue
        try:
            if marker.is_file() and marker.stat().st_mtime < cutoff:
                marker.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def _prune_turn_files(*, force=False):
    """Prune turn metadata while holding the audit lock."""
    stamp = pathlib.Path(MEMORY_DIR) / "turn_files_pruned"
    now = time.time()
    if not force:
        try:
            if 0 <= now - stamp.stat().st_mtime < TURN_FILE_PRUNE_INTERVAL:
                return
        except FileNotFoundError:
            pass
    cutoff = now - TURN_FILE_MAX_AGE
    _prune_audit_receipts(cutoff)
    _prune_exclusion_markers(cutoff)
    stamp.touch()


def cmd_stop():
    with _audit_guard():
        _rotate_audit()
        _prune_turn_files(force=True)
    return 0


def cmd_init():
    from .codex_install import HookImportError, register_hooks
    cfg = _load_config()
    if _connected_target(cfg) is None:
        _connect_checked(None).close()
    try:
        path, changed = register_hooks()
    except HookImportError as error:
        _err(f"N3MC: {error}")
        return 1
    action = "Registered" if changed else "Reusing"
    print(f"{action} UserPromptSubmit and Stop in {path}")
    print("Review and trust both N3MC-Free-Codex memory hooks in Settings → Hooks (CLI: /hooks).")
    return 0


_LIST_FIELDS = ("id", "timestamp", "agent_name", "content", "session_id", "turn_id", "owner_id", "local_id")
_RECALL_FIELDS = ("id", "timestamp", "agent_name", "turn_id", "content")


def _print_rows(rows, fmt, fields):
    for row in rows:
        if fmt == "jsonl":
            print(json.dumps({key: row[key] for key in fields}, ensure_ascii=False))
        else:
            print(_list_line(row))
    print(f"Total: {len(rows)} records", file=sys.stderr if fmt == "jsonl" else sys.stdout)


def cmd_list(since=None, until=None, fmt="text"):
    conn = _open_existing_db()
    rows = []
    if conn is not None:
        with contextlib.closing(conn):
            rows = get_all_memories(conn, since, until)
    _print_rows(rows, fmt, _LIST_FIELDS)
    return 0


def cmd_recall_thread(turn_id, before=2, after=2, fmt="text"):
    conn = _open_existing_db()
    rows = []
    if conn is not None:
        with contextlib.closing(conn):
            conn.row_factory = sqlite3.Row
            focus = conn.execute("SELECT rowid, session_id FROM memories WHERE turn_id=? ORDER BY rowid LIMIT 1",
                                 (turn_id,)).fetchone()
            if focus is not None and not focus["session_id"]:
                rows = conn.execute("SELECT * FROM memories WHERE turn_id=? ORDER BY rowid", (turn_id,)).fetchall()
            elif focus is not None:
                def limit(n):
                    return min(max(0, n), 2**63 - 1)
                rows = conn.execute("""
                    WITH origin AS (
                        SELECT MIN(rowid) AS lo, MAX(rowid) AS hi FROM memories WHERE turn_id=:turn
                    ), first_row AS (
                        SELECT turn_id, MIN(rowid) AS first_id, MAX(rowid) AS last_id
                        FROM memories WHERE turn_id IS NOT NULL AND turn_id<>:turn GROUP BY turn_id
                    ), neighbors AS (
                        SELECT f.* FROM first_row f JOIN memories m ON m.rowid=f.first_id
                        WHERE m.session_id=:session
                    ), prior AS (
                        SELECT turn_id FROM neighbors,origin WHERE last_id<lo ORDER BY last_id DESC LIMIT :b
                    ), later AS (
                        SELECT turn_id FROM neighbors,origin WHERE first_id>hi ORDER BY first_id LIMIT :a
                    )
                    SELECT * FROM memories
                    WHERE turn_id IN (SELECT :turn UNION ALL SELECT turn_id FROM prior
                                      UNION ALL SELECT turn_id FROM later)
                    ORDER BY rowid
                """, {"turn": turn_id, "session": focus["session_id"], "b": limit(before), "a": limit(after)}).fetchall()
    _print_rows(rows, fmt, _RECALL_FIELDS)
    return 0


def cmd_show_turn(turn_id):
    # Keep the original LF/CRLF sequences even on Windows.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")
    conn = _open_existing_db()
    rows = []
    if conn is not None:
        with contextlib.closing(conn):
            rows = get_memories_by_turn_id(conn, turn_id)
    for row in rows:
        print(f"--- {row['id']} saved={_fmt_saved(row['timestamp'])} ---")
        print(row["content"])
    print(f"Total: {len(rows)} records")
    return 0


def cmd_buffer(text, agent_name=None):
    if text == "-":
        try:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            raw = stream.read()
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        except UnicodeDecodeError:
            _err("N3MC: --buffer expects valid UTF-8 on stdin")
            return 1
    text = sanitize_surrogates(text)
    if not purify_text(text).strip():
        print("Skipped: empty.")
        return 0
    cfg = _load_config()
    target = _connected_target(cfg)
    status, reason = _save_record(text, cfg, False if target else _ensure_server_for_save(cfg), agent_name,
                                  os.environ.get("N3MC_FREE_CODEX_SESSION_ID") or None, target=target)
    if status == "error":
        return 1
    if status == "ok":
        print("Saved 1 record.")
    else:
        message = "server skipped the record"
        if isinstance(reason, str) and reason.strip():
            message = " ".join(sanitize_surrogates(reason).replace("_", " ").split()) or message
        print(f"Skipped: {message.rstrip('.')}.")
    return 0


def cmd_search(query, since=None, until=None):
    try:
        since, until = _parse_bounds(since, until)
    except ValueError as e:
        _err(str(e))
        return 2
    try:
        cfg = _load_config()
        query = sanitize_surrogates(query)[:cfg["search_query_max_chars"]]
        target = _connected_target(cfg)
        ready = bool(query.strip()) and target is None and ensure_server(cfg)
        output = _search_output(query, cfg, ready, os.environ.get("N3MC_FREE_CODEX_SESSION_ID") or None,
                                since, until, target=target)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        output = render_placeholder(f"_(memory search unavailable: could not complete search ({type(e).__name__}))_", [])
    sys.stdout.write(output)
    return 0


def cmd_repair():
    cfg = _load_config()
    if _connected_target(cfg):
        _err("N3MC: --repair is available in standalone mode only")
        return 1
    try:
        ready = ensure_server(cfg) and _FOREIGN_SERVER_ROOT is None
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        _err(f"N3MC: --repair skipped: could not prepare the local memory server ({type(e).__name__})")
        return 0
    if not ready:
        _err("N3MC: --repair skipped: the local memory server is unavailable")
        return 0
    try:
        response = _post("/repair", {}, timeout=None)
        count = response["count"]
        if response["status"] != "ok" or type(count) is not int or count < 0:
            raise ValueError("unexpected repair response")
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException) as e:
        _err(f"N3MC: --repair failed ({e})")
        return 1
    if count > 0:
        print(f"Repaired {count} record(s)")
    return 0


_FLAG_COMMANDS = ("init", "list", "stop", "repair", "reembed", "hook-submit", "save-claude-turn", "run-server")
_VALUE_COMMANDS = (("buffer", "TEXT"), ("search", "QUERY"), ("recall-thread", "TURN_ID"), ("show-turn", "TURN_ID"))
_COMMAND_OPTIONS = {"-h", "--help", *(f"--{name}" for name in _FLAG_COMMANDS),
                    *(f"--{name}" for name, _ in _VALUE_COMMANDS)}


def _build_parser():
    parser = argparse.ArgumentParser(prog="n3mc-free-codex",
                                     description="N3MemoryCore Free: persistent memory for Codex",
                                     allow_abbrev=False, add_help=False)
    command = parser.add_mutually_exclusive_group()
    command.add_argument("-h", "--help", action="store_true", help="show this help message and exit")
    for name in _FLAG_COMMANDS:
        command.add_argument(f"--{name}", action="store_true")
    for name, metavar in _VALUE_COMMANDS:
        command.add_argument(f"--{name}", metavar=metavar)
    parser.add_argument("--agent-id")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--format", choices=("text", "jsonl"))
    parser.add_argument("--before", type=int)
    parser.add_argument("--after", type=int)
    return parser


def main(argv=None):
    from .codex_entry import _utf8_streams, prompt_main, stop_main
    _utf8_streams()
    parser = _build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    options = parser._option_string_actions
    normalized = []
    it = iter(enumerate(raw_args))
    for i, arg in it:
        if arg in ("--buffer", "--search") and i + 1 < len(raw_args):
            value = raw_args[i + 1]
            if value.startswith("-") and value != "-" and value.split("=", 1)[0] not in options:
                normalized.append(f"{arg}={value}")
                next(it)
                continue
        normalized.append(arg)
    if sum(arg.split("=", 1)[0] in _COMMAND_OPTIONS for arg in normalized) > 1:
        parser.error("specify only one command")
    args = parser.parse_args(normalized)
    for value, enabled, flag in (
        (args.agent_id, args.buffer is not None, "--agent-id"),
        (args.since, args.search is not None or args.list, "--since"),
        (args.until, args.search is not None or args.list, "--until"),
        (args.format, args.list or args.recall_thread is not None, "--format"),
        (args.before, args.recall_thread is not None, "--before"),
        (args.after, args.recall_thread is not None, "--after"),
    ):
        if value is not None and not enabled:
            parser.error(f"{flag} is not available for the selected command")
    try:
        since, until = _parse_bounds(args.since, args.until)
    except ValueError as e:
        _err(str(e))
        return 2
    try:
        for flag, action in (
            (args.init, cmd_init), (args.stop, cmd_stop), (args.repair, cmd_repair),
            (args.reembed, cmd_reembed), (args.run_server, run_server),
            (args.hook_submit, prompt_main), (args.save_claude_turn, stop_main),
        ):
            if flag:
                return action()
        if args.buffer is not None:
            return cmd_buffer(args.buffer, args.agent_id)
        if args.search is not None:
            return cmd_search(args.search, args.since, args.until)
        if args.list:
            return cmd_list(since, until, args.format or "text")
        if args.show_turn is not None:
            return cmd_show_turn(args.show_turn)
        if args.recall_thread is not None:
            return cmd_recall_thread(args.recall_thread, 2 if args.before is None else args.before,
                                     2 if args.after is None else args.after, args.format or "text")
    except (OSError, ValueError, sqlite3.Error) as e:
        _err(f"N3MC: {e}")
        return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
