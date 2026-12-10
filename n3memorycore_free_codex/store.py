"""Durable writes, integrity checking, and resumable index maintenance."""

from contextlib import closing, contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

from uuid_extensions import uuid7

from . import paths, state
from .core import database as db, processor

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
        try:
            os.link(source, held)
        except FileNotFoundError:
            continue
        except OSError:
            temporary = held.with_name(held.name + "." + uuid4().hex)
            try:
                with source.open("rb") as incoming, temporary.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
                if not held.exists():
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
            paths.DB_PATH.replace(backup)
        for live in _sidecars():
            target = backup.with_name(backup.name + live.name.removeprefix(paths.DB_PATH.name))
            source = live if live.exists() else _held(live)
            if source.exists() and (source == live or not target.exists()):
                source.replace(target)
    except OSError as error:
        state.notify("db_quarantine_incomplete", f"Could not complete database quarantine at {backup}: {error}")
        raise
    marker.unlink()
    _drop_holds()
    state.clear_notice("db_quarantine_incomplete")
    state.notify("db_corrupt", f"The memory DB failed its integrity check and was set aside as {backup}. "
                 f"A new empty DB is in use. To recover records: sqlite3 {backup} .recover | sqlite3 recovered.db")


def _quarantine():
    name = paths.DB_PATH.name + ".corrupt-" + datetime.now().strftime("%Y%m%d%H%M%S")
    backup = paths.DB_PATH.with_name(name + ".bak")
    suffix = 2
    while backup.exists():
        backup = paths.DB_PATH.with_name(f"{name}-{suffix}.bak")
        suffix += 1
    state.atomic_write(_pending(), state.json_bytes({"backup": str(backup)}))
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
    with state.lock(paths.MEMORY_DIR / "db-open.lock", timeout=30, stale=300):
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
                            state.notify("embed_model_mismatch", "Configured embedding dimension differs from the vector index.")
                    except Exception as error:
                        state.diagnostic(f"N3MC: saved without embedding: {error}")
                rowid = db.insert_memory_once(
                    conn, str(uuid7()), content, state.timestamp(), cfg["owner_id"],
                    local_id=cfg["local_id"] if local_id is None else local_id,
                    agent_name=agent_name, session_id=session_for(session_id), turn_id=turn_id, embedding=vector,
                    model_name=cfg["embed_model"],
                )
    except (OSError, sqlite3.Error, ValueError) as error:
        state.notify("save_failed", FATAL_WARNING)
        state.diagnostic(f"N3MC: database write failed: {error}")
        return {"status": "error", "count": 0}
    state.clear_notice("save_failed")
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
                state.diagnostic("N3MC: the legacy vector model marker could not be read.")
        recorded = recorded or cfg["embed_model"]
        with db.write_transaction(conn):
            saved_model = db.get_meta(conn, "embed_model")
            if not saved_model:
                db.set_meta(conn, "embed_model", recorded)
                db.set_meta(conn, "embed_dim", db.vector_dimension(conn))
                db.set_meta(conn, "embed_model_at", state.timestamp())
            else:
                recorded = saved_model
    if recorded and recorded != cfg["embed_model"]:
        state.notify("embed_model_mismatch", f"Stored vectors use {recorded}. Run n3mc-free-codex --reembed "
                     f"to rebuild with {cfg['embed_model']}, or restore the configured model to {recorded}.")
    else:
        state.clear_notice("embed_model_mismatch")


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
                state.diagnostic(f"N3MC: vector repair deferred: {error}")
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
                        db.set_meta(conn, "embed_model_at", state.timestamp())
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
        raise ValueError(f"{model} makes {len(probe)}-dimensional vectors but memories_vec has {dimension}")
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
        state.diagnostic(f"Re-embedded {completed} / {total}")
    with db.write_transaction(conn):
        db.set_meta(conn, "embed_model", model)
        db.set_meta(conn, "embed_dim", dimension)
        db.set_meta(conn, "embed_model_at", state.timestamp())
        conn.execute("DELETE FROM meta WHERE key IN ('reembed_model', 'reembed_cursor')")
    state.clear_notice("embed_model_mismatch")
    return completed
