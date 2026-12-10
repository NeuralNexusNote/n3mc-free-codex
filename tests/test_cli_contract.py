"""Check the generated CLI and its read and save response contracts."""

import json
import sqlite3
from pathlib import Path
import subprocess
import sys

import pytest

from n3memorycore_free_codex import n3memory, paths


def test_show_turn_preserves_stored_newline_bytes(config):
    reply = "[claude] first\r\n\tsecond\nthird"
    n3memory.save_record(reply, config, session_id="s", turn_id="paired")
    n3memory.save_record("[user] question", config, session_id="s", turn_id="paired")
    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-B", "-m", "n3memorycore_free_codex.n3memory", "--show-turn", "paired"],
                            cwd=repo, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert reply.encode("utf-8") in result.stdout
    assert result.stdout.index(b"[user] question") < result.stdout.index(b"[claude] first")
    assert result.stdout.splitlines()[-1] == b"Total: 2 records"


@pytest.mark.parametrize("args", [["--list"], ["--recall-thread", "one"], ["--show-turn", "one"]])
def test_reading_missing_db_does_not_create_it(args, capsys):
    assert n3memory.main(args) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "No DB found at " in captured.err
    assert not paths.DB_PATH.exists()


def test_list_jsonl_uses_only_documented_fields(config, capsys):
    n3memory.save_record("manual record", config, agent_name="")
    assert n3memory.main(["--list", "--format", "jsonl"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["agent_name"] == ""
    assert set(row) == {"id", "timestamp", "agent_name", "content"}


@pytest.mark.parametrize("args", [["--list"], ["--recall-thread", "paired"]])
def test_tsv_has_four_fields_on_one_line(config, capsys, args):
    content = "本文\r\n\t" + "字" * 100
    n3memory.save_record(content, config, turn_id="paired")
    assert n3memory.main(args) == 0
    row, total = capsys.readouterr().out.splitlines()
    _, _, agent, snippet = row.split("\t")
    assert agent == "-"
    assert snippet == "本文   " + "字" * 75
    assert total == "Total: 1 records"


def test_negative_thread_count_is_usage_error(capsys):
    with pytest.raises(SystemExit) as error:
        n3memory.main(["--recall-thread", "one", "--before", "-1"])
    assert error.value.code == 2


@pytest.mark.parametrize("reply", [
    {}, {"status": "ok", "count": 0}, {"status": "ok", "count": True},
    {"status": "skipped", "count": False}, {"status": "ok", "count": 1.0},
])
def test_unconfirmed_standalone_write_uses_direct_db(reply, config, monkeypatch):
    monkeypatch.setattr(n3memory.Server, "call", lambda *_args, **_kwargs: reply)
    result, next_target = n3memory.capture("fallback row", config, n3memory.Server(19999), {"turn_id": "t"})
    assert result["status"] == "ok" and next_target.port is None
    with n3memory.open_existing() as conn:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "fallback row"


def test_unconfirmed_connected_write_never_uses_local_db(config, monkeypatch):
    monkeypatch.setattr(n3memory.Server, "call", lambda *_args, **_kwargs: {"status": "ok", "count": False})
    result, _ = n3memory.capture("remote row", config, n3memory.Server(19999, connected=True), {})
    assert result["status"] == "error"
    assert not paths.DB_PATH.exists()


def test_connected_management_is_refused(config, capsys):
    config.update(connect_server_port=19002, connect_server_root=str(paths.HOME_DIR.parent / "shared"))
    paths.CONFIG_FILE.write_bytes(paths.json_bytes(config))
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
    monkeypatch.setattr(n3memory, "ensure_server", failure)
    assert n3memory.main(command) == 0
    output = capsys.readouterr()
    if stdout:
        assert stdout in output.out
    else:
        assert output.out == ""
    assert "preparation" in output.err
    assert paths.DB_PATH.exists() == (command[0] == "--buffer")
