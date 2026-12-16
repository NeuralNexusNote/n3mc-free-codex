"""Codex hook registration, event validation, privacy and connected n3memory."""

import io
import json
import os
import time

import pytest

from n3memorycore_free_codex import codex_entry, codex_install, exclusion, n3memory, paths


def send(event, content, session="thread", turn="turn", **fields):
    key = "prompt" if event == "UserPromptSubmit" else "last_assistant_message"
    body = {"hook_event_name": event, "session_id": session, "turn_id": turn, key: content, **fields}
    return codex_entry.handle(event, io.BytesIO(json.dumps(body).encode("utf-8")))


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(n3memory, "ensure_server", lambda cfg, raw: n3memory.Server(None, problem="isolated"))


def test_pair_audit_and_storage_share_codex_ids(offline, capsys):
    assert send("UserPromptSubmit", "Where is the bridge?", session=None, thread_id="bridge-chat") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "memory search unavailable" in context
    assert send("Stop", "It is near 雪山駅.", session="bridge-chat") == 0
    assert send("Stop", "It is near 雪山駅.", session="bridge-chat") == 0
    assert capsys.readouterr().out == ""
    audit = [json.loads(line) for line in paths.AUDIT_LOG.read_text(encoding="utf-8").splitlines()]
    assert [row["hook"] for row in audit] == ["UserPromptSubmit", "Stop"]
    assert all(set(row) == {"ts", "hook", "raw", "payload"} for row in audit)
    assert n3memory.main(["--recall-thread", "turn", "--format", "jsonl"]) == 0
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert [row["content"] for row in records] == ["[user] Where is the bridge?", "[claude] It is near 雪山駅."]
    assert all(row["agent_name"] == "codex" for row in records)
    assert "Total: 2 records" in captured.err


def test_prompt_saved_if_recall_raises(offline, capsys, monkeypatch):
    def broken_recall(*args):
        raise RuntimeError("internal retrieval details")
    monkeypatch.setattr(n3memory, "recall", broken_recall)
    assert send("UserPromptSubmit", "Keep the bridge decision.") == 0
    response = json.loads(capsys.readouterr().out)
    assert "memory search unavailable" in response["hookSpecificOutput"]["additionalContext"]
    with n3memory.open_existing() as conn:
        assert [tuple(row) for row in conn.execute("SELECT turn_id, content FROM memories")] == [
            ("turn", "[user] Keep the bridge decision.")
        ]


@pytest.mark.parametrize("raw", [
    b"[]", b"null", b"{", b"\xff", b'{"session_id":"s","turn_id":"t","prompt":4}',
    b'{"session_id":"s","thread_id":"x","turn_id":"t","prompt":"one"}',
    b'{"session_id":"s","turn_id":" ","prompt":"one"}',
    b'{"session_id":"s","prompt":"one"}',
    b'{"session_id":"s","turn_id":"t","x":{"k":1,"k":2}}',
    b'{"session_id":"s","turn_id":"t","x":{"k":1,"k\\ud800":2}}',
    b'{"session_id":"s","turn_id":"t","x":[1e999]}',
    b'{"session_id":"s","turn_id":"t","x":NaN}',
    b'{"hook_event_name":"Stop","session_id":"s","turn_id":"t"}',
])
def test_invalid_event_cannot_touch_audit_or_db(raw, capsys):
    assert codex_entry.handle("UserPromptSubmit", io.BytesIO(raw)) == 1
    assert "invalid" in capsys.readouterr().err
    assert not paths.AUDIT_LOG.exists() and not paths.DB_PATH.exists()


@pytest.mark.parametrize("event,raw,reason", [
    ("UserPromptSubmit", b'{"prompt": "private event body",', "malformed JSON"),
    ("Stop", b'{"session_id":"first","thread_id":"second","turn_id":"t","last_assistant_message":"private event body"}',
     "session_id and thread_id disagree"),
])
def test_invalid_event_reports_reason_without_body(event, raw, reason, capsys):
    assert codex_entry.handle(event, io.BytesIO(raw)) == 1
    output = capsys.readouterr()
    assert output.out == "" and reason in output.err
    assert "private event body" not in output.err
    assert not paths.AUDIT_LOG.exists() and not paths.DB_PATH.exists()


@pytest.mark.parametrize("body", [None, "", " \t\r\n"])
def test_blank_body_only_audits(body, capsys):
    assert send("UserPromptSubmit", body) == 0
    assert capsys.readouterr().out == ""
    assert paths.AUDIT_LOG.is_file() and not paths.DB_PATH.exists()


@pytest.mark.parametrize("body", [
    "この会話の保存はやめてください", "これは保存しないでください。", "これを記録しないでください",
    "この内容は保存しないでください", "覚えないでください", "Please don’t save this reply",
    "Please don't save this conversation", "off the record", "前置き\u2028Please don't save this message",
])
def test_excluded_prompt_and_reply_leave_no_audit_body(body, capsys):
    assert send("UserPromptSubmit", body) == 0
    assert send("Stop", "response suppressed by the first event") == 0
    lines = capsys.readouterr().out.splitlines()
    assert all(json.loads(line)["systemMessage"] == exclusion.EXCLUDED_NOTICE for line in lines)
    assert len(lines) == 2
    marker, = paths.MEMORY_DIR.glob("skip_*")
    assert marker.stat().st_size == 0
    assert not paths.DB_PATH.exists() and not paths.AUDIT_LOG.exists()


@pytest.mark.parametrize("body", [
    "この関数は結果を保存しないで返すように直して", "Why does the hook never save the reply when the server is down?",
    "the password: required field is missing", "api_key: string in the OpenAPI schema",
    '"password":"required"', "API key: 環境変数から読みます", "password=xxxxxx", "ok", "sk-indices",
    "api_key = CREDENTIAL_FROM_ENV", "password = config['archive_password']",
    "『ここだけの話』という表現の意味は？",
])
def test_eligible_prompts_are_not_discarded(body, offline):
    assert send("UserPromptSubmit", body) == 0
    with n3memory.open_existing() as conn:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "[user] " + body


@pytest.mark.parametrize("credentials", [
    {"prompt": '"api_key": "synthetic-611"'},
    {"prompt": "password = `aBCd89-synthetic`"},
    {"prompt": "usual text", "details": [{"password": "Fictitious987!"}]},
    {"prompt": "-----BEGIN PRIVATE KEY-----"},
    {"prompt": "token sk" + "-example000011112222"},
])
def test_detected_credentials_are_excluded_before_io(credentials, capsys):
    assert send("UserPromptSubmit", None, **credentials) == 0
    assert json.loads(capsys.readouterr().out)["systemMessage"] == exclusion.EXCLUDED_NOTICE
    assert not paths.AUDIT_LOG.exists() and not paths.DB_PATH.exists()


def test_secret_only_in_reply_leaves_prompt(offline):
    assert send("UserPromptSubmit", "Check the format.") == 0
    assert send("Stop", 'password: "Fictitious987!"') == 0
    assert "Fictitious" not in paths.AUDIT_LOG.read_text(encoding="utf-8")
    with n3memory.open_existing() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1


def test_skip_marker_error_persists_safe_notice(monkeypatch, capsys):
    def unwritable(*args):
        raise PermissionError("denied")
    monkeypatch.setattr(exclusion, "mark", unwritable)
    content = "Please don't save this reply"
    assert send("UserPromptSubmit", content) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["systemMessage"] == exclusion.EXCLUSION_UNRECORDED_NOTICE
    notice = json.loads(paths.NOTICES_FILE.read_bytes())
    assert "exclusion_write_failed" in notice
    assert content not in paths.AUDIT_LOG.read_text(encoding="utf-8")
    assert not paths.DB_PATH.exists()


def test_audit_failure_does_not_discard_reply(offline, monkeypatch, capsys):
    def fail(*args):
        raise OSError("simulated audit failure")
    monkeypatch.setattr(paths, "audit_event", fail)
    assert send("Stop", "Reply still gets saved.") == 0
    assert "audit could not be written" in json.loads(capsys.readouterr().out)["systemMessage"]
    assert paths.DB_PATH.exists()


def test_prompt_keeps_context_on_save_failure(offline, monkeypatch, capsys):
    monkeypatch.setattr(n3memory, "save_record", lambda *args, **kwargs: {"status": "error"})
    assert send("UserPromptSubmit", "Eligible prompt.") == 0
    reply = json.loads(capsys.readouterr().out)
    assert "hookSpecificOutput" in reply and n3memory.FATAL_WARNING in reply["systemMessage"]
    assert send("Stop", "Later reply.") == 1


def _recall_row(record_id, content, **fields):
    return {"id": record_id, "content": content, "timestamp": "2026-01-01T00:00:00+00:00", "score": 0.9, **fields}


@pytest.mark.parametrize("invalid", [
    {"results": [{"score": 0.95}, _recall_row("overflow", "invalid numeric value", score=10**400)]},
    {"pairs": {"turn-a": [None, _recall_row("reply", "supplementary marker")]},
     "pair_timestamps": {"turn-a": 123}},
])
def test_partial_response_preserves_valid_hits_and_reports_loss(config, monkeypatch, capsys, invalid):
    first = _recall_row("first", "valid first marker", turn_id="turn-a")
    last = _recall_row("last", "valid second marker")
    result = dict(invalid, results=[first, *invalid.get("results", []), last])
    monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(12345, connected=True)))
    monkeypatch.setattr(n3memory.Server, "call", lambda self, path, body: result if path == "/search" else {
        "status": "ok", "count": 1})
    assert send("UserPromptSubmit", "Find the reference.") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert context.index("valid first marker") < context.index("valid second marker")
    assert "partial memory search" in context
    if "pairs" in invalid:
        assert "supplementary marker" in context
    assert "invalid numeric value" not in context


def test_invalid_results_only_are_reported_as_unavailable(config, monkeypatch, capsys):
    monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(12345)))
    monkeypatch.setattr(n3memory.Server, "call", lambda self, path, body: {"results": [None]} if path == "/search"
                        else {"status": "ok", "count": 1})
    paths.notify("test_notice", "Existing notice.")
    assert send("UserPromptSubmit", "Find the reference.") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "memory search unavailable" in context
    assert "No relevant memories found" not in context
    assert "Existing notice." in context


@pytest.mark.parametrize("connected", [False, True])
def test_bad_save_confirmation_never_discards_recalled_context(config, monkeypatch, capsys, connected):
    monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(12345, connected=connected)))
    def call(self, endpoint, body):
        if endpoint == "/search":
            return {"results": [_recall_row("marker", "retained search result")]}
        if endpoint == "/buffer":
            return {"status": [], "count": 1}
        return {"status": "ok", "count": 0}
    monkeypatch.setattr(n3memory.Server, "call", call)
    assert send("UserPromptSubmit", "Find the reference.") == 0
    output = json.loads(capsys.readouterr().out)
    assert "retained search result" in output["hookSpecificOutput"]["additionalContext"]
    assert paths.DB_PATH.exists() != connected
    assert ("systemMessage" in output) == connected


def test_unexpected_save_exception_keeps_recalled_context(config, monkeypatch, capsys):
    monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(12345, connected=True)))
    monkeypatch.setattr(n3memory.Server, "call",
                        lambda *args: {"results": [_recall_row("marker", "result before failure")]})
    def unexpected(*args):
        raise TypeError("forced exception in the save phase")
    monkeypatch.setattr(n3memory, "capture", unexpected)
    assert send("UserPromptSubmit", "Find the reference.") == 0
    output = json.loads(capsys.readouterr().out)
    assert "result before failure" in output["hookSpecificOutput"]["additionalContext"]
    assert n3memory.FATAL_WARNING in output["systemMessage"]


def test_raw_audit_payload_survives_code_purification_and_surrogates(offline):
    raw = "intro\n```\nsynthetic_content\n```\nend\ud800"
    assert send("UserPromptSubmit", raw) == 0
    line = json.loads(paths.AUDIT_LOG.read_bytes())
    assert "synthetic_content" in line["payload"]["prompt"]
    assert "\ud800" not in line["payload"]["prompt"]
    with n3memory.open_existing() as conn:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "[user] intro\n[code omitted]\nend"


def test_registration_preserves_unrelated_hooks_and_reuses_identical_settings(monkeypatch):
    monkeypatch.setattr(codex_install.subprocess, "run", lambda *args, **kwargs: None)
    registry = codex_install.hook_path()
    original = {"unknown": "preserve", "hooks": {"UserPromptSubmit": [{"hooks": [
        {"type": "command", "command": "other-app"},
        {"type": "command", "command": "python -m n3memorycore.codex_entry --prompt"},
    ]}]}}
    source = paths.json_bytes(original)
    registry.write_bytes(source)
    assert codex_install.register_hooks() == (registry, True)
    result = json.loads(registry.read_bytes())
    assert result["unknown"] == "preserve"
    assert result["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "other-app"
    for event, flag in codex_install.EVENTS.items():
        handlers = [handler for group in result["hooks"][event] for handler in group["hooks"]
                    if codex_install._is_ours(handler, flag)]
        handler, = handlers
        assert handler["timeout"] == 120
        assert handler["statusMessage"] == "N3MC-Free-Codex memory"
    assert codex_install.register_hooks() == (registry, False)
    backup, = registry.parent.glob("*.bak")
    assert backup.read_bytes() == source


def test_malformed_registry_is_left_intact(monkeypatch):
    monkeypatch.setattr(codex_install.subprocess, "run", lambda *args, **kwargs: None)
    registry = codex_install.hook_path()
    registry.write_bytes(b'{"oops":')
    with pytest.raises(ValueError):
        codex_install.register_hooks()
    assert registry.read_bytes() == b'{"oops":'


@pytest.mark.parametrize("target_state", ["ok", "wrong_root", "no_answer"])
def test_connected_hook_checks_root_each_time_and_never_writes_local_db(target_state, monkeypatch, capsys, config):
    remote = paths.HOME_DIR.parent / "remote"
    config.update(connect_server_port=29001, connect_server_root=str(remote))
    paths.CONFIG_FILE.write_bytes(paths.json_bytes(config))
    requested = []
    def request(port, endpoint, body=None, **kwargs):
        requested.append((port, endpoint, body))
        assert port == 29001
        if endpoint == "/health":
            if target_state == "no_answer":
                raise OSError("disconnected")
            return {"root": str(remote if target_state == "ok" else remote.parent), "code_version": "different"}
        if endpoint == "/search":
            return {"results": [], "pairs": {}, "pairs_omitted": {}}
        if endpoint == "/buffer":
            assert body["session_id"] == "thread" and body["turn_id"] == "turn"
            assert body["agent_name"] == "codex" and body["local_id"] and "owner_id" not in body
            return {"status": "ok", "count": 1}
        pytest.fail(f"Unexpected request to connected memory: {endpoint}")
    monkeypatch.setattr(n3memory, "request", request)
    assert send("UserPromptSubmit", "Which file is open?", cwd=str(remote)) == 0
    assert send("Stop", "A report.", cwd=str(remote)) == int(target_state != "ok")
    actual = [item[1] for item in requested]
    assert actual == (["/health", "/search", "/health", "/buffer", "/health", "/buffer"]
                      if target_state == "ok" else ["/health", "/health", "/health"])
    assert not paths.DB_PATH.exists()
    assert "Which file is open?" in paths.AUDIT_LOG.read_text(encoding="utf-8")
    if target_state != "ok":
        assert "memory search unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("prompt, folder", [
    ("This is an app-generated request. Suggest the next message.", None),
    ("Update the memory summary.", "memories_v2"),
])
def test_app_generated_request_and_reply_leave_nothing(prompt, folder, tmp_path, monkeypatch, capsys):
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    cwd = {"cwd": str(home / folder)} if folder else {}
    assert send("UserPromptSubmit", prompt, **cwd) == 0
    assert send("Stop", "1. Next suggested message", **cwd) == 0
    assert send("Stop", "1. Next suggested message", **cwd) == 0
    assert capsys.readouterr().out == ""
    assert not paths.AUDIT_LOG.exists() and not paths.DB_PATH.exists()
    assert len(list(paths.MEMORY_DIR.glob("app_*"))) == 1 and not list(paths.MEMORY_DIR.glob("skip_*"))


def test_worktree_under_codex_home_is_saved(offline, tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert send("UserPromptSubmit", "Fix the failing test.", cwd=str(home / "worktrees" / "a1" / "repo")) == 0
    with n3memory.open_existing() as conn:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "[user] Fix the failing test."
