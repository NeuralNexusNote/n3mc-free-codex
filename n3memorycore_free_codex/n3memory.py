"""Free Codex command line and local FastAPI server."""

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
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from threading import Timer
from time import monotonic, sleep, time as wall_time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, PositiveInt
from uuid_extensions import uuid7

from . import paths
from .core import database as db, processor

DEFAULT_CONFIG = paths.DEFAULT_CONFIG
_TIME_BOUND = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?P<clock>[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?)?"
)


# Local database and index maintenance

SESSION_ID = str(uuid4())
FATAL_WARNING = "Physical save failed. Current memories may be lost."
FTS_TEXT_RULES = "3"
_quick_checked = False


def session_for(given=None):
    return given or os.environ.get("N3MC_FREE_CODEX_SESSION_ID") or SESSION_ID


def _sidecars():
    return [paths.DB_PATH.with_name(paths.DB_PATH.name + suffix) for suffix in ("-wal", "-shm")]


def _held(path):
    return path.with_name(path.name + ".n3mc-hold")


def _pending():
    return paths.DB_PATH.with_name(paths.DB_PATH.name + ".quarantine-pending")


def _hold_sidecars():
    for source in _sidecars():
        held = _held(source)
        if held.exists():
            continue
        temporary = held.with_name(held.name + "." + uuid4().hex)
        try:
            with source.open("rb") as incoming, temporary.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
            temporary.replace(held)
        except FileNotFoundError:
            pass
        finally:
            temporary.unlink(missing_ok=True)


def _drop_holds():
    for source in _sidecars():
        _held(source).unlink(missing_ok=True)


def _finish_quarantine():
    marker = _pending()
    if not marker.is_file():
        return
    backup = Path(json.loads(marker.read_bytes())["backup"])
    if backup.parent != paths.DB_PATH.parent or not backup.name.startswith(paths.DB_PATH.name + ".corrupt-"):
        raise ValueError("invalid pending quarantine destination")
    try:
        if not backup.exists():
            source, target = paths.DB_PATH, backup
            paths.DB_PATH.replace(backup)
        for live in _sidecars():
            target = backup.with_name(backup.name + live.name.removeprefix(paths.DB_PATH.name))
            held = _held(live)
            source = live
            if target.exists():
                live.unlink(missing_ok=True)
            elif held.exists():
                live.unlink(missing_ok=True)
                source = held
                source.replace(target)
            elif live.exists():
                live.replace(target)
    except OSError as error:
        paths.notify("db_quarantine_incomplete", f"Could not complete database quarantine from {source} to {target}: {error}")
        raise
    marker.unlink()
    _drop_holds()
    paths.clear_notice("db_quarantine_incomplete")
    paths.notify("db_corrupt", f"The memory DB failed its integrity check and was set aside as {backup}. "
                 f"A new empty DB is in use. To recover records: sqlite3 {backup} .recover | sqlite3 recovered.db")


def _quarantine():
    name = paths.DB_PATH.name + ".corrupt-" + datetime.now().strftime("%Y%m%d%H%M%S")
    backup = paths.DB_PATH.with_name(name + ".bak")
    suffix = 2
    while backup.exists():
        backup = paths.DB_PATH.with_name(f"{name}-{suffix}.bak")
        suffix += 1
    paths.atomic_write(_pending(), paths.json_bytes({"backup": str(backup)}))
    try:
        paths.DB_PATH.replace(backup)
    except OSError:
        _pending().unlink(missing_ok=True)
        raise
    _finish_quarantine()


def _is_corruption(error):
    return (isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.OperationalError)
            and any(fragment in str(error).lower() for fragment in ("not a database", "malformed")))


def connect_checked(pragma=None):
    paths.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if pragma not in (None, "quick_check", "integrity_check"):
        raise ValueError("invalid integrity check")
    with paths.lock(paths.MEMORY_DIR / "db-open.lock", timeout=30, stale=300):
        _finish_quarantine()
        _hold_sidecars()
        conn = None
        try:
            conn = db.get_connection(paths.DB_PATH)
            if pragma and [row[0] for row in conn.execute(f"PRAGMA {pragma}")] != ["ok"]:
                raise sqlite3.DatabaseError("database disk image is malformed")
            db.init_db(conn)
        except BaseException as error:
            if conn is not None:
                conn.close()
            if not _is_corruption(error):
                _drop_holds()
                raise
            _quarantine()
            conn = db.get_connection(paths.DB_PATH)
            try:
                db.init_db(conn)
            except BaseException:
                conn.close()
                raise
        finally:
            if not _pending().exists():
                _drop_holds()
    return conn


@contextmanager
def open_db(*, direct=False):
    global _quick_checked
    if direct and not _quick_checked:
        conn = connect_checked("quick_check")
        _quick_checked = True
    elif _pending().exists() or not paths.DB_PATH.exists():
        conn = connect_checked()
    else:
        conn = db.get_connection(paths.DB_PATH)
        try:
            db.init_db(conn)
        except BaseException:
            conn.close()
            raise
    with closing(conn):
        yield conn


@contextmanager
def open_existing():
    if not paths.DB_PATH.is_file():
        raise FileNotFoundError(f"No DB found at {paths.DB_PATH}")
    if _pending().is_file():
        raise OSError("Database quarantine is pending")
    connection = sqlite3.connect(paths.DB_PATH.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    with closing(connection):
        yield connection


def save_record(content, cfg, *, embed=False, agent_name=None, local_id=None, session_id=None, turn_id=None):
    content = processor.sanitize_text(content)
    if not content.strip():
        return {"status": "skipped", "count": 0, "reason": "empty"}
    try:
        with open_db(direct=not embed) as conn:
            if db.check_exact_duplicate(conn, content, turn_id):
                rowid = None
            else:
                vector = None
                if embed:
                    try:
                        vector = processor.embed_passage(content, cfg["embed_model"])
                        if len(vector) != db.vector_dimension(conn):
                            vector = None
                            paths.notify("embed_model_mismatch", "Configured embedding dimension differs from the vector index.")
                    except Exception as error:
                        paths.diagnostic(f"N3MC: saved without embedding: {error}")
                rowid = db.insert_memory_once(
                    conn, str(uuid7()), content, paths.timestamp(), cfg["owner_id"],
                    local_id=cfg["local_id"] if local_id is None else local_id,
                    agent_name=agent_name, session_id=session_for(session_id), turn_id=turn_id, embedding=vector,
                    model_name=cfg["embed_model"],
                )
    except (OSError, sqlite3.Error, ValueError) as error:
        paths.notify("save_failed", FATAL_WARNING)
        paths.diagnostic(f"N3MC: database write failed: {error}")
        return {"status": "error", "count": 0}
    paths.clear_notice("save_failed")
    if rowid is None:
        return {"status": "skipped", "count": 0, "reason": "exact_duplicate"}
    return {"status": "ok", "count": 1}


def _repair_fts(conn, budget):
    # All text-rule migrations use the same row budget and persisted rowid cursors.
    changed = set()
    for marker, expected, cursor_key, indexes in (
        ("fts_punct_cleaned", "1", "fts_punct_cursor", db.FTS_TABLES[:1]),
        ("fts_text_rules", FTS_TEXT_RULES, "fts_text_cursor", db.FTS_TABLES),
        ("fts_bigram", "1", "fts_bigram_cursor", db.FTS_TABLES[1:]),
    ):
        if db.get_meta(conn, marker) == expected:
            continue
        while budget is None or budget > 0:
            block = min(200, budget) if budget is not None else 200
            with db.write_transaction(conn):
                cursor = int(db.get_meta(conn, cursor_key) or 0)
                rows = conn.execute("SELECT rowid, content FROM memories WHERE rowid>? ORDER BY rowid LIMIT ?",
                                    (cursor, block)).fetchall()
                for row in rows:
                    for index in indexes:
                        value = db.fts_values(row["content"])[db.FTS_TABLES.index(index)]
                        current = conn.execute(f"SELECT content FROM {index} WHERE rowid=?", (row["rowid"],)).fetchone()
                        if current is None or current[0] != value:
                            conn.execute(f"DELETE FROM {index} WHERE rowid=?", (row["rowid"],))
                            conn.execute(f"INSERT INTO {index}(rowid, content) VALUES (?, ?)", (row["rowid"], value))
                            changed.add(row["rowid"])
                if rows:
                    db.set_meta(conn, cursor_key, rows[-1]["rowid"])
                more = rows and conn.execute("SELECT 1 FROM memories WHERE rowid>? LIMIT 1",
                                             (rows[-1]["rowid"],)).fetchone()
                if not more:
                    db.set_meta(conn, marker, expected)
                    conn.execute("DELETE FROM meta WHERE key=?", (cursor_key,))
            if budget is not None:
                budget -= len(rows)
            if not more:
                break
    return changed, budget


def _check_model(conn, cfg):
    recorded = db.get_meta(conn, "embed_model")
    if not recorded:
        legacy = paths.MEMORY_DIR / "vec_model.txt"
        has_vectors = conn.execute("SELECT 1 FROM memories_vec LIMIT 1").fetchone()
        if has_vectors and legacy.is_file():
            try:
                recorded = legacy.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                paths.diagnostic("N3MC: the legacy vector model marker could not be read.")
        recorded = recorded or cfg["embed_model"]
        with db.write_transaction(conn):
            saved_model = db.get_meta(conn, "embed_model")
            if not saved_model:
                db.set_meta(conn, "embed_model", recorded)
                db.set_meta(conn, "embed_dim", db.vector_dimension(conn))
                db.set_meta(conn, "embed_model_at", paths.timestamp())
            else:
                recorded = saved_model
    if recorded and recorded != cfg["embed_model"]:
        configured = cfg["embed_model"]
        count = db.count_memories(conn)
        paths.notify("embed_model_mismatch",
                     f"The stored vectors were made with {recorded}, but config.json sets embed_model to {configured}. "
                     f"Search quality is degraded until they are re-made: run n3mc-free-codex --reembed "
                     f"(it re-embeds all {count} records with {configured}), or set embed_model back to {recorded}.")
    else:
        paths.clear_notice("embed_model_mismatch")


def run_repair(conn, cfg, max_records=None):
    _check_model(conn, cfg)
    changed, budget = _repair_fts(conn, max_records)
    cursor = 0
    while budget is None or budget > 0:
        rows = db.find_unindexed_memories(conn, min(200, budget) if budget is not None else 200, cursor)
        if not rows:
            break
        for row in rows:
            rowid = row["rowid"]
            try:
                vector = (processor.embed_passage(row["content"], cfg["embed_model"])
                          if db.vector_for(conn, rowid) is None else None)
            except Exception as error:
                paths.diagnostic(f"N3MC: vector repair deferred: {error}")
                vector = None
            with db.write_transaction(conn):
                updated = False
                if not conn.execute("SELECT 1 FROM memories WHERE rowid=? AND id=?", (rowid, row["id"])).fetchone():
                    continue
                for table, value in zip(db.FTS_TABLES, db.fts_values(row["content"])):
                    if conn.execute(f"INSERT INTO {table}(rowid, content) SELECT ?, ? "
                                    f"WHERE NOT EXISTS(SELECT 1 FROM {table} WHERE rowid=?)",
                                    (rowid, value, rowid)).rowcount > 0:
                        updated = True
                if vector is not None and len(vector) == db.vector_dimension(conn) and db.vector_for(conn, rowid) is None:
                    conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)",
                                 (rowid, db.serialize_vector(vector)))
                    if db.get_meta(conn, "embed_model") is None:
                        db.set_meta(conn, "embed_model", cfg["embed_model"])
                        db.set_meta(conn, "embed_dim", len(vector))
                        db.set_meta(conn, "embed_model_at", paths.timestamp())
                    updated = True
                if updated:
                    changed.add(rowid)
        cursor = rows[-1]["rowid"]
        if budget is not None:
            budget -= len(rows)
    return len(changed)


def reembed(conn, cfg):
    model = cfg["embed_model"]
    dimension = db.vector_dimension(conn)
    probe = processor.embed_passage("N3MemoryCore embedding preflight", model)
    if len(probe) != dimension:
        raise ValueError(
            f'N3MC: --reembed: {model} makes {len(probe)}-dimensional vectors but memories_vec has {dimension}; '
            'a different dimension needs the manual procedure in §3 "Embeddings".'
        )
    resuming = db.get_meta(conn, "reembed_model") == model
    raw = db.get_meta(conn, "reembed_cursor") if resuming else None
    if raw is not None and (not raw.isdecimal() or len(raw) > 19 or int(raw) > 2**63 - 1):
        raise ValueError("invalid reembed resume cursor")
    cursor = int(raw or 0)
    if cursor and not conn.execute("SELECT 1 FROM memories WHERE rowid=?", (cursor,)).fetchone():
        raise ValueError("reembed resume cursor does not reference a memory row")
    total = db.count_memories(conn)
    completed = conn.execute("SELECT count(*) FROM memories WHERE rowid<=?", (cursor,)).fetchone()[0]
    while rows := conn.execute(
        "SELECT rowid, content FROM memories WHERE rowid>? ORDER BY rowid LIMIT 200", (cursor,)
    ).fetchall():
        try:
            vectors = [(row["rowid"], processor.embed_passage(row["content"], model)) for row in rows]
            if any(len(vector) != dimension for _, vector in vectors):
                raise ValueError("embedding dimension changed during the batch")
        except Exception as error:
            raise ValueError(f"completed {completed} of {total} records: {error}") from error
        with db.write_transaction(conn):
            for rowid, vector in vectors:
                conn.execute("DELETE FROM memories_vec WHERE rowid=?", (rowid,))
                conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)",
                             (rowid, db.serialize_vector(vector)))
            cursor = rows[-1]["rowid"]
            db.set_meta(conn, "reembed_model", model)
            db.set_meta(conn, "reembed_cursor", cursor)
        completed += len(rows)
        paths.diagnostic(f"Re-embedded {completed} / {total}")
    with db.write_transaction(conn):
        db.set_meta(conn, "embed_model", model)
        db.set_meta(conn, "embed_dim", dimension)
        db.set_meta(conn, "embed_model_at", paths.timestamp())
        conn.execute("DELETE FROM meta WHERE key IN ('reembed_model', 'reembed_cursor')")
    paths.clear_notice("embed_model_mismatch")
    return completed


# Resident server transport and lifecycle

MODULE = "n3memorycore_free_codex.n3memory"
START_WAIT = 60
_START_COOLDOWN = 300
_opener = build_opener(ProxyHandler({}))


def request(port, endpoint, body=None, timeout=30):
    raw = None if body is None else paths.json_bytes(body)
    message = Request(f"http://127.0.0.1:{port}{endpoint}", data=raw,
                      headers={"Content-Type": "application/json"} if raw is not None else {})
    with _opener.open(message, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("server response is not a JSON object")
    return data


def _get(port, endpoint, timeout):
    return request(port, endpoint, timeout=timeout)


def _post(port, endpoint, body, timeout):
    return request(port, endpoint, body, timeout=timeout)


def _request_shutdown(port):
    return _post(port, "/shutdown", {"root": str(paths.HOME_DIR)}, timeout=5)


def health(port, timeout=1):
    try:
        return _get(port, "/health", timeout)
    except (HTTPError, URLError, OSError, ValueError):
        return None


def same_root(left, right):
    return (isinstance(left, (str, Path)) and bool(str(left).strip()) and os.path.isabs(left)
            and os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right)))


def health_decision(response, version):
    if response is None:
        return "none"
    root = response.get("root")
    if not isinstance(root, str) or not root.strip() or not os.path.isabs(root):
        return "legacy"
    if not same_root(root, paths.HOME_DIR):
        return "foreign"
    return "ok" if response.get("code_version") == version else "stale"


def _mtime_age(file):
    try:
        return wall_time() - file.stat().st_mtime
    except FileNotFoundError:
        return float("inf")


def _pid():
    try:
        data = paths.PID_FILE.read_text(encoding="ascii").strip()
        return int(data) if data.isdecimal() and len(data) < 12 and int(data) > 0 else None
    except (OSError, ValueError):
        return None


def _process(pid):
    if type(pid) is not int or not 0 < pid < 2**32:
        return None
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        arguments = process.cmdline()
        env = process.environ()
        candidate = env.get("N3MC_FREE_CODEX_HOME")
        if candidate:
            home = os.path.abspath(os.path.expanduser(candidate))
        else:
            user_home = env.get("USERPROFILE") if os.name == "nt" else env.get("HOME")
            if not user_home:
                return None
            home = Path(user_home) / ".n3mc-free-codex"
        if MODULE in arguments and "--run-server" in arguments and same_root(home, paths.HOME_DIR):
            return process
    except (psutil.Error, OSError, ValueError):
        pass
    return None


def _pid_at_port(port):
    try:
        import psutil
        return next((c.pid for c in psutil.net_connections(kind="tcp")
                     if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port), None)
    except (ImportError, OSError):
        return None
    except Exception:
        return None


def _drop_pid(pid):
    with paths.lock(paths.MEMORY_DIR / "pid.lock"):
        if _pid() == pid:
            paths.PID_FILE.unlink(missing_ok=True)
            try:
                paths.PID_FILE.with_suffix(".port.json").unlink(missing_ok=True)
            except OSError as error:
                paths.diagnostic(f"N3MC: could not remove the server port record: {error}")


def stop_owned(port, response=None):
    response = response if response is not None else health(port)
    if response is None:
        return True
    legacy = "root" not in response
    if legacy:
        if _process(response.get("pid") or _pid_at_port(port)) is None:
            _notify_stale()
            return False
    elif not same_root(response["root"], paths.HOME_DIR):
        return False
    try:
        acknowledged = _request_shutdown(port)
        if acknowledged.get("status") == "ok":
            end = monotonic() + 15
            while monotonic() < end:
                current = health(port)
                if current is None or (not legacy and not same_root(current.get("root"), paths.HOME_DIR)):
                    return True
                sleep(0.2)
    except HTTPError as error:
        if error.code in (404, 405) and _stop_legacy(port, response):
            return True
    except (OSError, ValueError):
        pass
    _notify_stale()
    return False


def _notify_stale():
    paths.notify("stale_server", "Cannot stop the old server. Another N3MC folder may be using the same "
                 "`server_port`. Check `server_port` in each folder's `config.json` and restart manually.")


def _stop_legacy(port, response):
    pid = response.get("pid") or _pid_at_port(port)
    process = _process(pid)
    if process is None:
        return False
    try:
        process.terminate()
        process.wait(timeout=15)
        _drop_pid(pid)
        return True
    except Exception as error:
        paths.diagnostic(f"N3MC: owned legacy server could not stop: {error}")
        return False


def _other_ports(process, current_port):
    ports = set()
    try:
        recorded = json.loads(paths.PID_FILE.with_suffix(".port.json").read_bytes())
        if isinstance(recorded, dict) and recorded.get("pid") == process.pid:
            port = recorded.get("port")
            if type(port) is int and 1 <= port <= 65535 and port != current_port:
                ports.add(port)
    except (OSError, ValueError):
        pass
    try:
        import psutil
        ports.update(item.laddr.port for item in process.net_connections(kind="tcp")
                     if item.status == psutil.CONN_LISTEN and item.laddr.port != current_port)
    except Exception:
        pass
    return ports


def stop_for_reembed(port):
    """Stop this data root's server, also checking a port used before a config edit."""
    process = _process(_pid())
    previous_ports = _other_ports(process, port) if process is not None else set()
    stopped = False
    for candidate in [port, *sorted(previous_ports)]:
        response = health(candidate)
        if response and same_root(response.get("root"), paths.HOME_DIR):
            if not stop_owned(candidate, response):
                return False
            if same_root((health(candidate) or {}).get("root"), paths.HOME_DIR):
                return False
            stopped = True
        elif candidate in previous_ports:
            return False
    return stopped or process is None


@dataclass(frozen=True)
class Server:
    port: int | None
    root: Path | None = None
    connected: bool = False
    problem: str = ""

    def unavailable_message(self):
        return (f"The N3MC server set in connect_server_port/connect_server_root ({self.root}, port {self.port}) "
                "is not answering or belongs to another folder. This turn was neither searched nor saved; "
                "it is kept only in audit.log.")

    def call(self, endpoint, body, *, timeout=30):
        if self.port is None:
            raise OSError(self.problem)
        if self.connected and not same_root((health(self.port, 5) or {}).get("root"), self.root):
            message = self.unavailable_message()
            paths.notify("shared_server_unavailable", message)
            raise OSError(message)
        if self.connected:
            paths.clear_notice("shared_server_unavailable")
        return _post(self.port, endpoint, body, timeout)


def connected_target(cfg):
    port, root = cfg["connect_server_port"], cfg["connect_server_root"]
    if port is None and root is None:
        paths.clear_notice("connection_incomplete")
        paths.clear_notice("shared_server_unavailable")
        return None
    if (type(port) is int and 1 <= port <= 65535 and isinstance(root, str) and root.strip()
            and os.path.isabs(root) and not same_root(root, paths.HOME_DIR)):
        paths.clear_notice("connection_incomplete")
        return Server(port, Path(root), True)
    paths.notify("connection_incomplete", "connect_server_port and connect_server_root must both be set to valid "
                 "values to share another N3MC server's memory. This folder keeps its own memory until then.")
    paths.clear_notice("shared_server_unavailable")
    return None


def _classify(response, port, version, *, repair_stale=False):
    verdict = health_decision(response, version)
    if verdict == "legacy" and repair_stale and "root" not in response and stop_owned(port, response):
        return None
    if verdict in ("legacy", "foreign"):
        paths.notify("port_conflict", f"Port {port} belongs to an unverified or different memory server.")
        return Server(None, problem="the configured port belongs to another or unverified memory server")
    if verdict == "stale" and repair_stale and stop_owned(port, response):
        return None
    if verdict in ("ok", "stale"):
        paths.SERVER_START_FAILED.unlink(missing_ok=True)
        for key in ("port_conflict", "server_start_failed"):
            paths.clear_notice(key)
        if verdict == "ok":
            paths.clear_notice("stale_server")
        return Server(port, paths.HOME_DIR)
    return None


def _wait_ready(port, version, child=None):
    end = monotonic() + START_WAIT
    while monotonic() < end:
        result = _classify(health(port), port, version)
        if result is not None:
            return result
        if child is not None and child.poll() is not None:
            message = (f"The N3MC memory server could not start (exit code {child.returncode}). "
                       f"See {paths.SERVER_LOG} for the reason.")
            paths.SERVER_START_FAILED.touch()
            paths.notify("server_start_failed", message)
            pid = _pid()
            if pid == child.pid or _process(pid) is None:
                _drop_pid(pid)
            return Server(None, problem=message)
        sleep(0.5)
    return Server(None, problem="the memory server is still starting")


def _launch():
    flags = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
             if os.name == "nt" else {"start_new_session": True})
    command = paths.python_cmd()
    package_parent = Path(__file__).resolve().parent.parent
    in_checkout = Path.cwd() == package_parent and "-I" not in command and "-P" not in command
    env = dict(os.environ, N3MC_FREE_CODEX_HOME=str(paths.HOME_DIR), N3MC_FREE_CODEX_RESERVED_PID="1")
    with paths.SERVER_LOG.open("ab") as stream:
        if stream.tell() > 1024 * 1024:
            stream.truncate(0)
        return subprocess.Popen([*command, "-m", MODULE, "--run-server"], env=env,
                                cwd=package_parent if in_checkout else paths.HOME_DIR,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream, **flags)


def ensure_server(cfg, raw):
    port, version = cfg["server_port"], paths.compute_code_version(raw)
    result = _classify(health(port), port, version, repair_stale=True)
    if result is not None:
        return result
    if _mtime_age(paths.SERVER_START_FAILED) < _START_COOLDOWN:
        return Server(None, problem="the memory server is in its restart cooldown")
    pid = _pid()
    owned = _process(pid)
    if owned:
        for old_port in _other_ports(owned, port):
            previous = health(old_port)
            if previous and same_root(previous.get("root"), paths.HOME_DIR) and stop_owned(old_port, previous):
                _drop_pid(pid)
                break
        else:
            return _wait_ready(port, version)
    try:
        with paths.lock(paths.MEMORY_DIR / "pid.lock"):
            if paths.PID_FILE.exists():
                try:
                    import psutil
                except ImportError:
                    psutil = None
                pid_now = _pid()
                fresh = _mtime_age(paths.PID_FILE) < START_WAIT
                starting = ((pid_now is None and fresh) or (psutil is None and fresh)
                            or bool(_process(pid_now)))
                if not starting:
                    paths.PID_FILE.unlink()
            else:
                starting = False
            child = None
            if not starting:
                paths.PID_FILE.touch(exist_ok=False)
                try:
                    child = _launch()
                    paths.PID_FILE.write_text(str(child.pid), encoding="ascii")
                except OSError:
                    paths.PID_FILE.unlink(missing_ok=True)
                    raise
        return _wait_ready(port, version, child)
    except OSError as error:
        paths.diagnostic(f"N3MC: could not start the memory server: {error}")
        return Server(None, problem="the memory server could not be started")


def claim_server_pid(port):
    reserved = os.environ.pop("N3MC_FREE_CODEX_RESERVED_PID", None) == "1"
    with paths.lock(paths.MEMORY_DIR / "pid.lock"):
        if reserved:
            import psutil
            parents = {process.pid for process in psutil.Process().parents()}
            if not paths.PID_FILE.exists() or _pid() not in parents | {os.getpid()}:
                raise FileExistsError("the startup reservation does not belong to this server")
        else:
            paths.PID_FILE.touch(exist_ok=False)
        paths.PID_FILE.write_text(str(os.getpid()), encoding="ascii")
        try:
            paths.atomic_write(paths.PID_FILE.with_suffix(".port.json"), paths.json_bytes({
                "pid": os.getpid(), "port": port,
            }))
        except OSError as error:
            paths.diagnostic(f"N3MC: could not record the server port: {error}")


def _parse_time_bound(value, *, until=False):
    try:
        match = _TIME_BOUND.fullmatch(value)
        if match is None:
            raise ValueError("invalid date or time format")
        if match["clock"] is None:
            parsed = datetime.combine(date.fromisoformat(value), time.max if until else time.min)
        else:
            parsed = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
    except (TypeError, ValueError) as error:
        option = "--until" if until else "--since"
        raise ValueError(f"{option}: cannot read {value!r} (use 2026-11-13 or 2026-11-13T09:00)") from error
    try:
        parsed = parsed.astimezone(timezone.utc)
    except (OSError, ValueError):
        parsed = parsed.replace(tzinfo=timezone.utc)
    except OverflowError:
        parsed = (datetime.min if parsed.year < 2 else datetime.max).replace(tzinfo=timezone.utc)
    return parsed.isoformat(timespec="microseconds")


def parse_bounds(since, until):
    start = _parse_time_bound(since) if since is not None else None
    end = _parse_time_bound(until, until=True) if until is not None else None
    if start and end and start > end:
        raise ValueError("--since is later than --until")
    return start, end


class BufferRequest(BaseModel):
    content: str
    agent_name: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    local_id: str | None = None


class SearchRequest(BaseModel):
    query: str
    session_id: str | None = None
    since: str | None = None
    until: str | None = None


class RepairRequest(BaseModel):
    max_records: PositiveInt | None = None


class ShutdownRequest(BaseModel):
    root: str


@asynccontextmanager
async def _lifespan(server):
    if not hasattr(server.state, "config"):
        server.state.config, raw = paths.load_config()
        server.state.code_version = paths.compute_code_version(raw)
        server.state.port = server.state.config["server_port"]
    with closing(connect_checked("integrity_check")) as conn:
        _check_model(conn, server.state.config)
    try:
        processor.get_model(server.state.config["embed_model"])
    except Exception as error:
        paths.diagnostic(f"N3MC: vector indexing is temporarily unavailable: {error}")
    yield


app = FastAPI(lifespan=_lifespan)


@app.middleware("http")
async def _protect_local_memory(request, call_next):
    port = getattr(app.state, "port", DEFAULT_CONFIG["server_port"])
    if request.headers.get("host", "").lower() not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
        return JSONResponse({"detail": "Local Host required"}, status_code=403)
    if "origin" in request.headers:
        return JSONResponse({"detail": "Origin is not accepted"}, status_code=403)
    return await call_next(request)


@app.exception_handler(Exception)
def _unhandled(request, error):
    paths.diagnostic(f"N3MC: {type(error).__name__}: {error}")
    return JSONResponse({"status": "error", "message": "Memory operation failed"}, status_code=500)


@app.get("/health")
def api_health():
    return {"status": "ok", "root": str(paths.HOME_DIR), "code_version": app.state.code_version,
            "pid": os.getpid()}


@app.post("/buffer")
def api_buffer(body: BufferRequest):
    fields = body.model_dump(exclude={"content"})
    already_chunked = body.turn_id is not None and db.ROLE.match(body.content)
    content = body.content if already_chunked else processor.purify_text(body.content)
    return save_record(content, app.state.config, embed=True, **fields)


@app.post("/search")
def api_search(body: SearchRequest):
    try:
        start, end = parse_bounds(body.since, body.until)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    with open_db() as conn:
        return processor.hybrid_search(conn, processor.sanitize_text(body.query), app.state.config,
                                       body.session_id, start, end)


@app.post("/repair")
def api_repair(body: RepairRequest | None = None):
    with open_db() as conn:
        count = run_repair(conn, app.state.config, body.max_records if body else None)
    return {"status": "ok", "count": count}


@app.get("/list")
def api_list():
    with open_db() as conn:
        rows = db.get_all_memories(conn)
    return {"records": rows, "total": len(rows)}


def _exit_server():
    runtime = getattr(app.state, "runtime", None)
    if runtime:
        _drop_pid(os.getpid())
        runtime.should_exit = True


@app.post("/shutdown")
def api_shutdown(body: ShutdownRequest):
    if not same_root(body.root, paths.HOME_DIR):
        raise HTTPException(403, "root mismatch")
    timer = Timer(0.1, _exit_server)
    timer.daemon = True
    timer.start()
    return {"status": "ok"}


@app.delete("/delete/{record_id}")
@app.post("/gc")
@app.post("/import")
def _pro_feature(record_id: str | None = None):
    raise HTTPException(403, "Pro feature")


def run_server():
    import uvicorn

    cfg, raw = paths.load_config()
    port = cfg["server_port"]
    if health(port) is not None:
        paths.diagnostic("N3MC: a memory server already listens on the configured port.")
        return 1
    if cfg["bind_host"] != "127.0.0.1":
        paths.diagnostic("N3MC: use bind_host 127.0.0.1. The memory server has no authentication.")
    paths.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    claim_server_pid(port)
    try:
        app.state.config, app.state.code_version, app.state.port = cfg, paths.compute_code_version(raw), port
        server = uvicorn.Server(uvicorn.Config(app, host=cfg["bind_host"], port=port, log_level="warning"))
        app.state.runtime = server
        server.run()
        return 0 if server.started else 1
    finally:
        _drop_pid(os.getpid())


def prepare():
    cfg, raw = paths.load_config()
    target = connected_target(cfg)
    if target is None:
        try:
            target = ensure_server(cfg, raw)
        except (OSError, ValueError, RuntimeError) as error:
            paths.diagnostic(f"N3MC: memory server preparation failed: {error}")
            target = Server(None, problem="local server preparation failed")
    return cfg, target


def _confirmed(reply):
    return (type(reply.get("count")) is int
            and (reply.get("status"), reply["count"]) in (("ok", 1), ("skipped", 0)))


def capture(content, cfg, target, fields):
    """Return the save result and the transport to use for the remaining chunks."""
    if target.port is not None:
        body = dict({"content": content}, **fields)
        if target.connected:
            body["local_id"] = cfg["local_id"]
        else:
            body.pop("project", None)
        try:
            reply = target.call("/buffer", body)
            if _confirmed(reply):
                paths.clear_notice("save_failed")
                return reply, target
            paths.diagnostic("N3MC: server did not confirm the save.")
        except (OSError, ValueError) as error:
            paths.diagnostic(f"N3MC: save request failed: {error}")
        if target.connected:
            paths.notify("shared_server_unavailable", target.unavailable_message())
            return {"status": "error", "count": 0}, target
        target = Server(None, problem="local save request failed")
    direct_fields = {key: value for key, value in fields.items() if key != "project"}
    return save_record(content, cfg, **direct_fields), target


def _validated_results(data):
    incomplete = "results" not in data

    def field(name, expected):
        nonlocal incomplete
        value = data.get(name, expected())
        if not isinstance(value, expected):
            incomplete = True
            return expected()
        return value

    def text(value):
        return isinstance(value, str) and processor.sanitize_text(value) == value

    def valid_rows(rows, *, ranked=False):
        nonlocal incomplete
        if not isinstance(rows, list):
            incomplete = True
            return []
        kept = []
        for row in rows:
            if not isinstance(row, dict) or not all(text(row.get(key)) for key in ("id", "content", "timestamp")):
                incomplete = True
                continue
            if ranked:
                value = row.get("score")
                try:
                    finite = type(value) in (float, int) and math.isfinite(value)
                except OverflowError:
                    finite = False
                if not finite:
                    incomplete = True
                    continue
                row = dict(row)
                for key in ("turn_id", "agent_name"):
                    if row.get(key) is not None and not text(row[key]):
                        incomplete = True
                        del row[key]
            kept.append(row)
        return kept

    def per_turn(name, validator):
        nonlocal incomplete
        kept = {}
        for turn, value in field(name, dict).items():
            if text(turn) and validator(value):
                kept[turn] = value
            else:
                incomplete = True
        return kept

    results = valid_rows(field("results", list), ranked=True)
    pairs = {}
    for turn, rows in per_turn("pairs", lambda value: isinstance(value, list)).items():
        valid = valid_rows(rows)
        if valid:
            pairs[turn] = valid
    omitted = per_turn("pairs_omitted", lambda value: type(value) is int and value > 0)
    times = per_turn("pair_timestamps", text)
    sources = field("search_failed_sources", list)
    pair_failures = field("pairs_failed", list)
    failed = [source for source in sources if source in ("vector", "trigram", "bigram")]
    failed_pairs = [turn for turn in pair_failures if text(turn)]
    incomplete |= len(failed) != len(sources) or len(failed_pairs) != len(pair_failures)
    return {"results": results, "pairs": pairs, "pairs_omitted": omitted,
            "search_failed_sources": failed, "pair_timestamps": times, "pairs_failed": failed_pairs,
            "response_incomplete": incomplete}


def recall(query, cfg, target, session_id=None, since=None, until=None):
    body = {"query": processor.sanitize_text(query), "session_id": session_id, "since": since, "until": until}
    if not target.connected:
        body["query"] = body["query"][:cfg["search_query_max_chars"]]
    reason, result = None, {}
    try:
        result = _validated_results(target.call("/search", body))
    except (OSError, ValueError, OverflowError) as error:
        if target.port is not None:
            paths.diagnostic(f"N3MC: memory search failed: {error}")
        reason = ("the connected N3MC server is not available" if target.connected else
                  target.problem or "the local memory server did not answer")
        if target.connected:
            paths.notify("shared_server_unavailable", target.unavailable_message())
    return processor.render_memory_context(body["query"], result, paths.take_notices(),
                                           pair_dedupe=cfg["pair_dedupe_enabled"], connected=target.connected,
                                           unavailable=reason)


def _show_rows(rows, jsonl, *, thread=False):
    fields = ("id", "timestamp", "agent_name", "content")
    json_fields = ("id", "timestamp", "agent_name", "turn_id", "content") if thread else fields
    tsv_escape = str.maketrans("\n\r\t", "   ")
    for row in rows:
        if jsonl:
            print(json.dumps({field: row.get(field) for field in json_fields}, ensure_ascii=False))
        else:
            agent = row.get("agent_name")
            values = (row["id"], row["timestamp"], "-" if agent is None else agent, row["content"][:80])
            print("\t".join(str(value).translate(tsv_escape) for value in values))
    if not jsonl or thread:
        print(f"Total: {len(rows)} records", file=sys.stderr if jsonl else sys.stdout)


def _thread(conn, target, before, after):
    available = db.columns(conn)
    if "turn_id" not in available:
        return []
    seed = dict(conn.execute("SELECT min(rowid) AS first, max(rowid) AS last FROM memories WHERE turn_id=?",
                             (target,)).fetchone())
    if seed["first"] is None:
        return []
    origin = dict(conn.execute("SELECT * FROM memories WHERE rowid=?", (seed["first"],)).fetchone())
    if not origin.get("session_id"):
        return [dict(row) for row in conn.execute("SELECT * FROM memories WHERE turn_id=? ORDER BY rowid", (target,))]
    sql = """WITH groups AS (
                SELECT turn_id, min(rowid) AS first, max(rowid) AS last
                FROM memories WHERE turn_id IS NOT NULL GROUP BY turn_id
             ), same_session AS (
                SELECT groups.* FROM groups JOIN memories first_row ON first_row.rowid=groups.first
                WHERE first_row.session_id=? AND groups.turn_id<>?
             ), preceding AS (
                SELECT turn_id FROM same_session WHERE last < ? ORDER BY last DESC LIMIT ?
             ), following AS (
                SELECT turn_id FROM same_session WHERE first > ? ORDER BY first LIMIT ?
             )
             SELECT * FROM memories WHERE turn_id=? OR turn_id IN (SELECT turn_id FROM preceding)
                        OR turn_id IN (SELECT turn_id FROM following) ORDER BY rowid"""
    params = (origin["session_id"], target, seed["first"], before, seed["last"], after, target)
    return [dict(row) for row in conn.execute(sql, params)]


def _read_local(args):
    if args.list and (args.since is not None or args.until is not None):
        try:
            start, end = parse_bounds(args.since, args.until)
        except ValueError as error:
            paths.diagnostic(str(error))
            return 2
    else:
        start = end = None
    with open_existing() as conn:
        if args.list:
            _show_rows(db.get_all_memories(conn, start, end), args.format == "jsonl")
        elif args.recall_thread is not None:
            _show_rows(_thread(conn, args.recall_thread, args.before, args.after),
                       args.format == "jsonl", thread=True)
        else:
            rows = db.get_memories_by_turn_id(conn, args.show_turn)
            for row in rows:
                print(f'--- {row["id"]} saved={processor.fmt_saved(row["timestamp"])} ---\n{row["content"]}')
            print(f"Total: {len(rows)} records")
    return 0


def _buffer(text, agent):
    if text == "-":
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        raw = stream.read()
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        except UnicodeError:
            paths.diagnostic("N3MC: standard input is not valid UTF-8.")
            return 1
    text = processor.purify_text(text)
    cfg, target = prepare()
    result, _ = capture(text, cfg, target, {"agent_name": agent, "session_id": session_for()})
    if result["status"] == "error":
        paths.diagnostic(FATAL_WARNING)
        return 1
    if result["status"] == "skipped":
        print("Skipped: " + str(result.get("reason", "unspecified")))
    else:
        print("Saved 1 record.")
    return 0


def _search(args):
    try:
        parse_bounds(args.since, args.until)
    except ValueError as error:
        paths.diagnostic(str(error))
        return 2
    try:
        cfg, target = prepare()
        print(recall(args.search, cfg, target, os.environ.get("N3MC_FREE_CODEX_SESSION_ID") or None, args.since, args.until), end="")
    except (OSError, ValueError, RuntimeError) as error:
        paths.diagnostic(f"N3MC: local memory configuration could not be loaded: {error}")
        print(processor.render_memory_context(args.search, {}, unavailable="configuration could not be loaded"), end="")
    return 0


def _maintain(reembed_requested):
    try:
        cfg, raw = paths.load_config()
    except (OSError, ValueError, RuntimeError) as error:
        paths.diagnostic(f"N3MC: skipped repair: {error}" if not reembed_requested else f"N3MC: --reembed: {error}")
        return int(reembed_requested)
    if connected_target(cfg) is not None:
        paths.diagnostic("This command works on this folder's own memory; it is not available while "
                         "connect_server_port and connect_server_root are set.")
        return 1
    if reembed_requested:
        with paths.lock(paths.MEMORY_DIR / "reembed.lock", timeout=1, stale=86400):
            if not stop_for_reembed(cfg["server_port"]):
                raise OSError("N3MC: --reembed: the memory server of this folder could not be stopped; nothing was changed")
            with open_db() as conn:
                count = reembed(conn, cfg)
        print(f'Re-embedded {count} record(s) with {cfg["embed_model"]}.')
        return 0
    try:
        target = ensure_server(cfg, raw)
    except (OSError, ValueError, RuntimeError) as error:
        paths.diagnostic(f"N3MC: skipped repair during server preparation: {error}")
        return 0
    if target.port is None:
        paths.diagnostic(f"N3MC: skipped repair: {target.problem}")
        return 0
    reply = target.call("/repair", {}, timeout=300)
    if reply.get("status") != "ok" or type(reply.get("count")) is not int or reply["count"] < 0:
        raise OSError("repair request did not succeed")
    if reply["count"]:
        print(f'Repaired {reply["count"]} record(s).')
    return 0


def _init():
    from .codex_install import register_hooks

    cfg, _ = paths.load_config()
    if connected_target(cfg) is None:
        with open_db():
            pass
    target, changed = register_hooks()
    print(f'{"Registered" if changed else "Reusing"} UserPromptSubmit and Stop in {target}')
    print("Review and trust both N3MC-Free-Codex memory hooks in Settings → Hooks (CLI: /hooks).")
    return 0


def _parse_args(argv):
    parser = argparse.ArgumentParser(prog="n3mc-free-codex")
    commands = parser.add_mutually_exclusive_group()
    for name in ("init", "list", "repair", "reembed", "stop", "run-server", "hook-submit", "save-claude-turn"):
        commands.add_argument("--" + name, action="store_true")
    for name in ("buffer", "search", "show-turn", "recall-thread"):
        commands.add_argument("--" + name)
    parser.add_argument("--agent-id")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--format", choices=("tsv", "jsonl"))
    parser.add_argument("--before", type=int)
    parser.add_argument("--after", type=int)
    args = parser.parse_args(argv)
    requirements = (
        (args.agent_id is not None, args.buffer is not None, "--agent-id requires --buffer"),
        (args.since is not None or args.until is not None, args.search is not None or args.list,
         "--since and --until require --search or --list"),
        (args.format is not None, args.list or args.recall_thread is not None, "--format requires --list or --recall-thread"),
        (args.before is not None or args.after is not None,
         args.recall_thread is not None, "--before and --after require --recall-thread"),
    )
    for used, allowed, message in requirements:
        if used and not allowed:
            parser.error(message)
    for option in ("before", "after"):
        value = getattr(args, option)
        if value is None:
            setattr(args, option, 2)
        elif not 0 <= value < 2**63:
            parser.error(f"--{option} must be a nonnegative integer within the SQLite limit")
    return args, parser


def main(argv=None):
    paths.utf8_streams()
    args, parser = _parse_args(argv)
    try:
        if args.run_server:
            return run_server()
        if args.init:
            return _init()
        if args.stop:
            paths.housekeeping(force=True)
            return 0
        if args.hook_submit or args.save_claude_turn:
            from .codex_entry import prompt_main, stop_main
            return prompt_main() if args.hook_submit else stop_main()
        if args.buffer is not None:
            return _buffer(args.buffer, args.agent_id)
        if args.search is not None:
            return _search(args)
        if args.list or args.show_turn is not None or args.recall_thread is not None:
            return _read_local(args)
        if args.repair or args.reembed:
            return _maintain(args.reembed)
    except (OSError, sqlite3.Error, UnicodeError, ValueError, RuntimeError) as error:
        paths.diagnostic(str(error))
        return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
