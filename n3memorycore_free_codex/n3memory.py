"""Free Codex command line and local FastAPI server."""

import os as _os
import sys as _sys

if __name__ == "__main__":
    _cwd = _os.path.normcase(_os.path.abspath(_os.getcwd()))
    _parent = _os.path.normcase(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    if _sys.path and _os.path.normcase(_os.path.abspath(_sys.path[0])) == _cwd != _parent:
        del _sys.path[0]

import argparse
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, time, timezone
import json
import math
import os
import re
import sqlite3
import sys
from threading import Timer

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, PositiveInt

from . import paths, state, store, transport
from .core import database as db, processor

DEFAULT_CONFIG = state.DEFAULT_CONFIG
_TIME_BOUND = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?P<clock>[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?)?"
)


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
        server.state.config, raw = state.load_config()
        server.state.code_version = state.compute_code_version(raw)
        server.state.port = server.state.config["server_port"]
    with closing(store.connect_checked("integrity_check")) as conn:
        store._check_model(conn, server.state.config)
    try:
        processor.get_model(server.state.config["embed_model"])
    except Exception as error:
        state.diagnostic(f"N3MC: vector indexing is temporarily unavailable: {error}")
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
    state.diagnostic(f"N3MC: {type(error).__name__}: {error}")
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
    return store.save_record(content, app.state.config, embed=True, **fields)


@app.post("/search")
def api_search(body: SearchRequest):
    try:
        start, end = parse_bounds(body.since, body.until)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    with store.open_db() as conn:
        return processor.hybrid_search(conn, processor.sanitize_text(body.query), app.state.config,
                                       store.session_for(body.session_id), start, end)


@app.post("/repair")
def api_repair(body: RepairRequest | None = None):
    with store.open_db() as conn:
        count = store.run_repair(conn, app.state.config, body.max_records if body else None)
    return {"status": "ok", "count": count}


@app.get("/list")
def api_list():
    with store.open_db() as conn:
        rows = db.get_all_memories(conn)
    return {"records": rows, "total": len(rows)}


def _exit_server():
    runtime = getattr(app.state, "runtime", None)
    if runtime:
        transport._drop_pid(os.getpid())
        runtime.should_exit = True


@app.post("/shutdown")
def api_shutdown(body: ShutdownRequest):
    if not transport.same_root(body.root, paths.HOME_DIR):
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

    cfg, raw = state.load_config()
    port = cfg["server_port"]
    if transport.health(port) is not None:
        state.diagnostic("N3MC: a memory server already listens on the configured port.")
        return 1
    if cfg["bind_host"] != "127.0.0.1":
        state.diagnostic("N3MC: use bind_host 127.0.0.1. The memory server has no authentication.")
    paths.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    transport.claim_server_pid(port)
    try:
        app.state.config, app.state.code_version, app.state.port = cfg, state.compute_code_version(raw), port
        server = uvicorn.Server(uvicorn.Config(app, host=cfg["bind_host"], port=port, log_level="warning"))
        app.state.runtime = server
        server.run()
        return 0 if server.started else 1
    finally:
        transport._drop_pid(os.getpid())


def prepare():
    cfg, raw = state.load_config()
    target = transport.connected_target(cfg)
    if target is None:
        try:
            target = transport.ensure_server(cfg, raw)
        except (OSError, ValueError, RuntimeError) as error:
            state.diagnostic(f"N3MC: memory server preparation failed: {error}")
            target = transport.Server(None, problem="local server preparation failed")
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
                return reply, target
            state.diagnostic("N3MC: server did not confirm the save.")
        except (OSError, ValueError) as error:
            state.diagnostic(f"N3MC: save request failed: {error}")
        if target.connected:
            state.notify("shared_server_unavailable", "The connected memory server did not confirm the save.")
            return {"status": "error", "count": 0}, target
        target = transport.Server(None, problem="local save request failed")
    direct_fields = {key: value for key, value in fields.items() if key != "project"}
    return store.save_record(content, cfg, **direct_fields), target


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
            state.diagnostic(f"N3MC: memory search failed: {error}")
        reason = ("the connected N3MC server is not available" if target.connected else
                  target.problem or "the local memory server did not answer")
        if target.connected:
            state.notify("shared_server_unavailable", f"{reason} (port {target.port})")
    return processor.render_memory_context(body["query"], result, state.take_notices(),
                                           pair_dedupe=cfg["pair_dedupe_enabled"], connected=target.connected,
                                           unavailable=reason)


def _show_rows(rows, jsonl, *, thread=False):
    fields = ("id", "timestamp", "agent_name", "turn_id", "content") if thread else (
        "id", "timestamp", "agent_name", "content")
    for row in rows:
        if jsonl:
            print(json.dumps({field: row.get(field) for field in fields}, ensure_ascii=False))
        else:
            print("\t".join(str(row.get(field) or "") for field in fields))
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
            state.diagnostic(str(error))
            return 2
    else:
        start = end = None
    with store.open_existing() as conn:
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
            state.diagnostic("N3MC: standard input is not valid UTF-8.")
            return 1
    text = processor.purify_text(text)
    cfg, target = prepare()
    result, _ = capture(text, cfg, target, {"agent_name": agent, "session_id": store.session_for()})
    if result["status"] == "error":
        state.diagnostic(store.FATAL_WARNING)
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
        state.diagnostic(str(error))
        return 2
    try:
        cfg, target = prepare()
        print(recall(args.search, cfg, target, store.session_for(), args.since, args.until), end="")
    except (OSError, ValueError, RuntimeError) as error:
        state.diagnostic(f"N3MC: local memory configuration could not be loaded: {error}")
        print(processor.render_memory_context(args.search, {}, unavailable="configuration could not be loaded"), end="")
    return 0


def _maintain(reembed):
    try:
        cfg, raw = state.load_config()
    except (OSError, ValueError, RuntimeError) as error:
        state.diagnostic(f"N3MC: skipped repair: {error}" if not reembed else f"N3MC: reembed failed: {error}")
        return int(reembed)
    if transport.connected_target(cfg) is not None:
        state.diagnostic("This command works on this folder's own memory; it is not available while "
                         "connect_server_port and connect_server_root are set.")
        return 1
    if reembed:
        with state.lock(paths.MEMORY_DIR / "reembed.lock", timeout=1, stale=86400):
            if not transport.stop_for_reembed(cfg["server_port"]):
                raise OSError("N3MC: --reembed: the memory server of this folder could not be stopped; nothing was changed")
            with store.open_db() as conn:
                count = store.reembed(conn, cfg)
        print(f'Re-embedded {count} record(s) with {cfg["embed_model"]}.')
        return 0
    try:
        target = transport.ensure_server(cfg, raw)
    except (OSError, ValueError, RuntimeError) as error:
        state.diagnostic(f"N3MC: skipped repair during server preparation: {error}")
        return 0
    if target.port is None:
        state.diagnostic(f"N3MC: skipped repair: {target.problem}")
        return 0
    reply = target.call("/repair", {}, timeout=300)
    if reply.get("status") != "ok" or type(reply.get("count")) is not int or reply["count"] < 0:
        raise OSError("repair request did not succeed")
    if reply["count"]:
        print(f'Repaired {reply["count"]} record(s).')
    return 0


def _init():
    from .codex_install import register_hooks

    cfg, _ = state.load_config()
    if transport.connected_target(cfg) is None:
        with store.open_db():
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
            state.housekeeping(force=True)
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
        state.diagnostic(str(error))
        return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
