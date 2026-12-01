import base64
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from n3memorycore_free_codex import codex_entry, codex_install, n3memory as nm


def emit(kind, text, **extra):
    key = "prompt" if kind == "UserPromptSubmit" else "last_assistant_message"
    data = {"session_id": "s", "turn_id": "t", key: text, **extra}
    return codex_entry.handle(kind, io.StringIO(json.dumps(data)))


def test_registration_preserves_unrelated_and_is_idempotent(capsys):
    target = codex_install.hooks_path()
    other = {"type": "command", "command": "other"}
    old = {"type": "command", "command": "python -m n3memorycore.codex_entry --prompt"}
    source = json.dumps({"extra": 1, "hooks": {"UserPromptSubmit": [{"hooks": [other, old]}]}})
    target.write_text(source, encoding="utf-8")
    assert nm.cmd_init() == 0
    state = json.loads(target.read_bytes())
    assert state["extra"] == 1
    assert state["hooks"]["UserPromptSubmit"][0]["hooks"][0] == other
    for kind, flag in codex_install.EVENT_FLAGS.items():
        handlers = [h for b in state["hooks"][kind] for h in b["hooks"]]
        chosen = [h for h in handlers if codex_install._owns_handler(h, flag)]
        assert len(chosen) == 1 and chosen[0]["timeout"] == 120
    assert codex_install.register_hooks() == (target, False)
    assert [p.read_text(encoding="utf-8") for p in target.parent.glob("hooks.json.*.bak")] == [source]


def test_invalid_registry_is_untouched():
    target = codex_install.hooks_path()
    target.write_bytes(b'{"hooks":')
    with pytest.raises(ValueError):
        codex_install.register_hooks()
    assert target.read_bytes() == b'{"hooks":'


def test_windows_hook_with_spaces():
    exe = r"C:\A B\it's\python.exe"
    cmd = codex_install.handler_command("--prompt", exe, windows=True)
    assert "& 'C:\\A B\\it''s\\python.exe' -I -m" in base64.b64decode(cmd.split()[-1]).decode("utf-16le")


def test_chunked_exchange_and_audit_retry(monkeypatch, paths, capsys):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    assert emit("UserPromptSubmit", "ok") == 0
    assert "additionalContext" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    answer = "応答 " + ("段落の記録。\n" * 245)
    assert emit("Stop", answer) == emit("Stop", answer) == 0
    assert not capsys.readouterr().out
    with nm.contextlib.closing(nm.get_connection(nm.DB_PATH)) as conn:
        rows = nm.get_memories_by_turn_id(conn, "t")
    assert rows[0]["content"] == "[user] ok" and len(rows) > 5
    assert {row["session_id"] for row in rows} == {"s"}
    assert all("[claude " in row["content"] for row in rows[1:])
    audit = [json.loads(line) for line in (paths["mem"] / "audit.log").read_text(encoding="utf-8").splitlines()]
    assert [row["hook"] for row in audit] == ["UserPromptSubmit", "Stop"]
    assert not (paths["mem"] / "memory_context.md").exists()


@pytest.mark.parametrize("text,extra", [
    ("Please don’t save this reply", {}),
    ("あいう\u2028この会話の保存はやめてください", {}),
    ('{"api_key":"synthetic-abcdef1234"}', {}),
    ("API key = \x60synthetic-abcdef1234\x60", {}),
    ("normal", {"metadata": {"nested": {"password": "synthetic-abcdef1234"}}}),
])
def test_exclusion(text, extra, paths, monkeypatch, capsys):
    def unexpected():
        pytest.fail("an excluded event loaded configuration")
    monkeypatch.setattr(nm, "_load_config", unexpected)
    assert emit("UserPromptSubmit", text, **extra) == 0
    assert "systemMessage" in json.loads(capsys.readouterr().out)
    assert emit("Stop", "otherwise harmless response") == 0
    assert "systemMessage" in json.loads(capsys.readouterr().out)
    assert not (paths["mem"] / "audit.log").exists()
    assert len(list(paths["mem"].glob("skip_*"))) == 1


@pytest.mark.parametrize("fields", [{"thread_id": "wrong"}, {"turn_id": ""}, {"session_id": None},
                                     {"hook_event_name": "Stop"}])
def test_invalid_event_has_no_side_effects(fields, paths):
    assert emit("UserPromptSubmit", "sample", **fields) == 1
    assert not (paths["mem"] / "audit.log").exists()


def test_surrogates_never_reach_audit(monkeypatch, paths):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    raw = b'{"thread_id":"fallback","turn_id":"1","prompt":"left\\ud800right"}'
    assert codex_entry.handle("UserPromptSubmit", io.BytesIO(raw)) == 0
    row = json.loads((paths["mem"] / "audit.log").read_text(encoding="utf-8"))
    assert row["payload"]["prompt"] == "leftright"
    assert r"\ud800" not in row["raw"]


def test_connected_search_and_failed_save(monkeypatch, paths, capsys):
    cfg = dict(nm._load_config(), connect_server_port=18525, connect_server_root=str(paths["tmp"]))
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    ops = []
    def health(port):
        ops.append(("verify", port))
        return {"root": str(paths["tmp"]), "code_version": "older"}
    def post(path, data, port=None):
        ops.append((path, data))
        if path == "/search":
            return {"results": [], "pairs": {}, "no_evidence": True}
        return {"status": "error"}
    monkeypatch.setattr(nm, "_health", health)
    monkeypatch.setattr(nm, "_post", post)
    assert emit("UserPromptSubmit", "何日？", cwd=str(paths["tmp"] / "project")) == 0
    result = json.loads(capsys.readouterr().out)
    assert "No stored record answers" in result["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" in result
    assert [op for op, _ in ops] == ["verify", "/search", "verify", "/buffer"]
    assert ops[-1][1]["local_id"] == cfg["local_id"] and ops[-1][1]["project"] == "project"
    assert "owner_id" not in ops[-1][1]
    assert not (paths["mem"] / "n3memory.db").exists()


def test_foreign_target_is_never_used(monkeypatch, paths):
    cfg = dict(nm._load_config(), connect_server_root=str(paths["tmp"]), connect_server_port=18525)
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["home"])})
    monkeypatch.setattr(nm, "_post", lambda *a, **k: pytest.fail("foreign root"))
    assert emit("Stop", "ok") == 1
    assert not (paths["mem"] / "n3memory.db").exists()


def test_installed_hook_resolves_outside_repo(tmp_path):
    (tmp_path / "n3memorycore_free_codex.py").write_text("raise RuntimeError('wrong package')", encoding="utf-8")
    cp = subprocess.run([sys.executable, "-I", "-m", "n3memorycore_free_codex.codex_entry", "--help"],
                        cwd=tmp_path, check=True, capture_output=True, env=dict(os.environ))
    assert b"--prompt" in cp.stdout and b"--stop" in cp.stdout


@pytest.mark.parametrize("connected", [False, True])
def test_partial_search_response_reaches_codex(monkeypatch, capsys, paths, connected):
    cfg = dict(nm._load_config())
    if connected:
        cfg.update(connect_server_port=18525, connect_server_root=str(paths["tmp"]))
        monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["tmp"])})
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)

    def post(path, body, **kwargs):
        if path != "/search":
            return {"status": "ok", "count": 0}
        assert body["query"] == "search phrase" and body["session_id"] == "s"
        timestamp = "2026-12-01T12:00:00+00:00"
        return {
            "results": [
                {"content": "first hit", "score": 0.9, "timestamp": timestamp},
                {"content": "broken hit", "score": "invalid", "timestamp": timestamp},
                None,
                {"content": "second\ud800 hit", "score": 0.8, "timestamp": timestamp},
            ],
            "pairs": {"exchange": [None, {"content": "retained reply"}], "invalid": "not a list"},
            "pairs_omitted": {"invalid": -1, "exchange": 2},
        }

    monkeypatch.setattr(nm, "_post", post)
    assert emit("UserPromptSubmit", "search phrase") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert context.index("first hit") < context.index("second hit") < context.index("retained reply")
    assert "broken hit" not in context and "2 more chunk(s)" in context
    assert "Some ranked search results could not be displayed" in context
    assert "Supplementary exchanges could not be displayed in full" in context


def test_broken_ranked_results_report_unavailable_and_keep_pending_notices(monkeypatch):
    cfg = nm._load_config()
    calls = []

    def take_notices():
        calls.append(True)
        return ["pending notice"] if len(calls) == 1 else []

    monkeypatch.setattr(nm, "_take_notices", take_notices)
    monkeypatch.setattr(nm, "_post", lambda *a, **kw: {"results": [{"content": "broken"}]})
    context = nm._search_output("query", cfg, True)
    assert "pending notice" in context
    assert "memory search unavailable" in context and len(calls) == 1
