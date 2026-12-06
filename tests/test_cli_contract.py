import json
import subprocess
import sys

import pytest

from n3memorycore_free_codex import n3memory as nm
from n3memorycore_free_codex.core.database import get_vector
from tests.conftest import add, basis


@pytest.mark.parametrize("args", [
    ["--list", "--stop"], ["--stop", "--before", "1"], ["--repair", "--format", "jsonl"],
    ["--list", "--list"], ["--buffer=one", "--buffer", "two"], ["--help", "--list"],
])
def test_bad_options(args, capsys):
    with pytest.raises(SystemExit) as caught:
        nm.main(args)
    assert caught.value.code == 2


@pytest.mark.parametrize("args", [["--list"], ["--recall-thread", "unknown"]])
def test_empty_jsonl(args, capsys):
    assert nm.main(args + ["--format", "jsonl"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and "Total: 0 records" in out.err


@pytest.mark.parametrize("command", [["--search", "query"], ["--list"]])
@pytest.mark.parametrize("flag,value", [
    ("--since", ""), ("--until", ""), ("--since", "2026-12-01T09:00+09:60"),
    ("--until", "2026-12-01T09:00-0061"),
])
def test_explicit_invalid_time_bounds_fail_before_access(command, flag, value, monkeypatch, capsys):
    def unexpected(*args):
        pytest.fail("invalid CLI bounds reached config or the database")
    monkeypatch.setattr(nm, "_load_config", unexpected)
    monkeypatch.setattr(nm, "_open_existing_db", unexpected)
    assert nm.main([*command, flag, value]) == 2
    out = capsys.readouterr()
    assert not out.out
    assert f"{flag}: cannot read" in out.err


def test_buffer_empty_agent_and_jsonl(monkeypatch, capsys):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    assert nm.main(["--buffer", "日本語\nand text", "--agent-id", ""]) == 0
    assert "Saved 1 record." in capsys.readouterr().out
    assert nm.main(["--list", "--format", "jsonl"]) == 0
    out = capsys.readouterr()
    row = json.loads(out.out)
    assert row["content"] == "日本語\nand text" and row["agent_name"] == ""
    assert set(row) == set(nm._LIST_FIELDS)
    assert out.err == "Total: 1 records\n"


def test_bad_repair_response(monkeypatch):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    assert nm.cmd_repair() == 0
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)
    monkeypatch.setattr(nm, "_post", lambda *a, **k: {"status": "error"})
    assert nm.cmd_repair() == 1


def test_connected_buffer_reports_the_targets_skip_reason(monkeypatch, capsys, paths):
    cfg = dict(nm._load_config(), connect_server_port=18525, connect_server_root=str(paths["tmp"]))
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["tmp"])})
    monkeypatch.setattr(nm, "_post", lambda *a, **kw: {"status": "skipped", "reason": "empty", "count": 0})
    assert nm.main(["--buffer", "text"]) == 0
    assert capsys.readouterr().out == "Skipped: empty.\n"
    assert not (paths["mem"] / "n3memory.db").exists()


def test_show_turn_preserves_mixed_line_endings_in_stdout(conn, paths):
    content = "[user] first\r\nsecond\tcolumn\nlast"
    nm.insert_memory(conn, "test", content, "2026-12-01T00:00:00+00:00", "owner", turn_id="turn")
    output = subprocess.run(
        [sys.executable, "-I", "-m", "n3memorycore_free_codex.n3memory", "--show-turn", "turn"],
        cwd=paths["tmp"], capture_output=True, check=True, timeout=30,
    )
    assert content.encode("utf-8") in output.stdout
    assert b"Total: 1 records" in output.stdout


@pytest.mark.parametrize("response", [
    {"status": "ok", "count": 0},
    {"status": "ok"},
    {"status": "ok", "count": True},
    {"status": "skipped", "count": 1},
])
def test_connected_buffer_rejects_invalid_save_confirmation(monkeypatch, capsys, cfg, paths, response):
    cfg.update(connect_server_port=18525, connect_server_root=str(paths["tmp"]))
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["tmp"])})
    monkeypatch.setattr(nm, "_post", lambda *args, **kwargs: response)
    assert nm.main(["--buffer", "a record the server has not confirmed"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "could not save" in output.err
    assert not (paths["mem"] / "n3memory.db").exists()


@pytest.mark.parametrize("args", [["--search", "query"], ["--repair"]])
def test_server_preparation_error_uses_the_command_contract(monkeypatch, capsys, args):
    def inaccessible(cfg):
        raise PermissionError("cannot read the server PID file")

    monkeypatch.setattr(nm, "ensure_server", inaccessible)
    assert nm.main(args) == 0
    output = capsys.readouterr()
    if args[0] == "--search":
        assert output.out.startswith("# Recalled Memory Context\n")
        assert "memory search unavailable" in output.out and "PermissionError" in output.out
    else:
        assert output.out == ""
        assert "--repair skipped" in output.err and "PermissionError" in output.err


def test_buffer_still_saves_when_server_preparation_raises(monkeypatch, conn, capsys):
    def inaccessible(cfg):
        raise PermissionError("the server configuration could not be inspected")

    monkeypatch.setattr(nm, "ensure_server", inaccessible)
    assert nm.main(["--buffer", "keep this despite a server preparation error"]) == 0
    output = capsys.readouterr()
    assert output.out == "Saved 1 record.\n" and "PermissionError" in output.err
    assert [r["content"] for r in nm.get_all_memories(conn)] == [
        "keep this despite a server preparation error",
    ]


def test_buffer_does_not_use_server_with_a_malformed_health_root(monkeypatch, conn, capsys):
    monkeypatch.setattr(nm, "_get", lambda *args, **kwargs: {"status": "ok", "root": ["unexpected"]})

    def unexpected(*args, **kwargs):
        pytest.fail("the unverified server received a command")

    monkeypatch.setattr(nm, "_post", unexpected)
    assert nm.main(["--buffer", "keep this in the local database"]) == 0
    output = capsys.readouterr()
    assert output.out == "Saved 1 record.\n" and "did not report its folder" in output.err
    assert [r["content"] for r in nm.get_all_memories(conn)] == ["keep this in the local database"]


def test_reembed_batch_failure_reports_error_and_retains_resume_cursor(conn, cfg, monkeypatch, capsys):
    add(conn, "first record", basis(0))
    add(conn, "second record", basis(0))
    monkeypatch.setattr(nm, "REPAIR_BATCH", 1)

    def encode(text, *, name):
        if text == "second record":
            raise RuntimeError("embedding interrupted")
        return basis(1)

    monkeypatch.setattr(nm, "embed_passage", encode)
    assert nm.main(["--reembed"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "Re-embedded 1 / 2" in output.err
    assert "embedding interrupted" in output.err
    assert nm.get_meta(conn, "reembed_cursor") == "1"
    assert nm.get_meta(conn, "reembed_model") == cfg["embed_model"]
    assert get_vector(conn, 1)[:2] == [0.0, 1.0]
    assert get_vector(conn, 2)[:2] == [1.0, 0.0]
