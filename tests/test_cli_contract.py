"""Check the generated CLI and its read and save response contracts."""

import json
import sqlite3
from pathlib import Path
import subprocess
import sys

import pytest

from n3memorycore_free_codex import n3memory, paths, state, store, transport


def test_date_bounds_are_utc_with_microseconds():
    first, last = n3memory.parse_bounds("2026-03-05T12:34:56.123456+09:00", "2026-03-05T12:00Z")
    assert first == "2026-03-05T03:34:56.123456+00:00"
    assert last == "2026-03-05T12:00:00.000000+00:00"
    assert n3memory.parse_bounds("1969-01-01", "9999-12-31")[0].endswith("+00:00")


@pytest.mark.parametrize("command", [["--search", "subject"], ["--list"]])
@pytest.mark.parametrize("bound", ["2026-01-01T09:00+00:60", "2026-01-01X09:00"])
def test_invalid_iso_datetime_is_a_cli_usage_error(command, bound, capsys):
    assert n3memory.main([*command, "--since", bound]) == 2
    output = capsys.readouterr()
    assert output.out == "" and "--since: cannot read" in output.err
    assert not paths.DB_PATH.exists()


def test_show_turn_preserves_stored_newline_bytes(config):
    reply = "[claude] first\r\n\tsecond\nthird"
    store.save_record(reply, config, session_id="s", turn_id="paired")
    store.save_record("[user] question", config, session_id="s", turn_id="paired")
    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-B", "-m", "n3memorycore_free_codex.n3memory", "--show-turn", "paired"],
                            cwd=repo, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert reply.encode("utf-8") in result.stdout
    assert result.stdout.index(b"[user] question") < result.stdout.index(b"[claude] first")
    assert result.stdout.splitlines()[-1] == b"Total: 2 records"


def test_recall_cli_filters_parallel_conversations_and_uses_small_query_limit(config, capsys):
    for index in range(14):
        for session in ("letter", "other"):
            store.save_record(f"[user] item {index}", config, session_id=session, turn_id=f"{session}{index}")
    with store.open_existing() as conn:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
        rows = n3memory._thread(conn, "letter6", 6, 5)
    assert [row["turn_id"] for row in rows] == [f"letter{i}" for i in range(12)]
    assert n3memory.main(["--recall-thread", "letter6", "--before", "0", "--after", "0", "--format", "jsonl"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["turn_id"] == "letter6"
    assert output.err == "Total: 1 records\n"


@pytest.mark.parametrize("args", [["--list"], ["--recall-thread", "one"], ["--show-turn", "one"]])
def test_reading_missing_db_does_not_create_it(args, capsys):
    assert n3memory.main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "No DB found at " in captured.err
    assert not paths.DB_PATH.exists()


def test_list_jsonl_uses_only_documented_fields(config, capsys):
    store.save_record("manual record", config, agent_name="")
    assert n3memory.main(["--list", "--format", "jsonl"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["agent_name"] == ""
    assert set(row) == {"id", "timestamp", "agent_name", "content"}


def test_negative_thread_count_is_usage_error(capsys):
    with pytest.raises(SystemExit) as error:
        n3memory.main(["--recall-thread", "one", "--before", "-1"])
    assert error.value.code == 2


@pytest.mark.parametrize("reply", [
    {}, {"status": "ok", "count": 0}, {"status": "ok", "count": True},
    {"status": "skipped", "count": False}, {"status": "ok", "count": 1.0},
])
def test_unconfirmed_standalone_write_uses_direct_db(reply, config, monkeypatch):
    monkeypatch.setattr(transport.Server, "call", lambda *_args, **_kwargs: reply)
    result, next_target = n3memory.capture("fallback row", config, transport.Server(19999), {"turn_id": "t"})
    assert result["status"] == "ok" and next_target.port is None
    with store.open_existing() as conn:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "fallback row"


def test_unconfirmed_connected_write_never_uses_local_db(config, monkeypatch):
    monkeypatch.setattr(transport.Server, "call", lambda *_args, **_kwargs: {"status": "ok", "count": False})
    result, _ = n3memory.capture("remote row", config, transport.Server(19999, connected=True), {})
    assert result["status"] == "error"
    assert not paths.DB_PATH.exists()


def test_connected_management_is_refused(config, capsys):
    config.update(connect_server_port=19002, connect_server_root=str(paths.HOME_DIR.parent / "shared"))
    paths.CONFIG_FILE.write_bytes(state.json_bytes(config))
    assert n3memory.main(["--repair"]) == 1
    assert n3memory.main(["--reembed"]) == 1
    assert "it is not available while connect_server_port" in capsys.readouterr().err


@pytest.mark.parametrize("command,stdout", [
    (["--buffer", "fallback text"], "Saved 1 record."),
    (["--search", "subject"], "memory search unavailable"),
    (["--repair"], ""),
])
def test_server_preparation_runtime_failure_matches_cli_contract(command, stdout, config, capsys, monkeypatch):
    def failure(*args):
        raise RuntimeError("server preparation background task failed")
    monkeypatch.setattr(transport, "ensure_server", failure)
    assert n3memory.main(command) == 0
    output = capsys.readouterr()
    if stdout:
        assert stdout in output.out
    else:
        assert output.out == ""
    assert "preparation" in output.err
    assert paths.DB_PATH.exists() == (command[0] == "--buffer")
