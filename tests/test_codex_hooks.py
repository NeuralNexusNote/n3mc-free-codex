import base64
import http.client
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from n3memorycore_free_codex import codex_entry, codex_install, exclusion, n3memory as nm
from n3memorycore_free_codex.core import database, processor
from tests.conftest import add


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


@pytest.mark.parametrize("stale", [True, False])
def test_register_replaces_stale_lock_only(monkeypatch, stale):
    target = codex_install.hooks_path()
    lock = target.with_name(target.name + ".n3mc.lock")
    lock.touch()
    if stale:
        old = time.time() - 120
        os.utime(lock, (old, old))
    monkeypatch.setattr(codex_install, "LOCK_WAIT_SECONDS", 0)
    if stale:
        assert codex_install.register_hooks() == (target, True)
        assert target.exists() and not lock.exists()
    else:
        with pytest.raises(TimeoutError) as error:
            codex_install.register_hooks()
        assert str(lock) in str(error.value) and "remove this lock file" in str(error.value)
        assert lock.exists() and not target.exists()


def test_register_replaces_owned_exe_handlers_and_preserves_other_products(monkeypatch):
    target = codex_install.hooks_path()
    old_prompt = {"type": "command", "command": r'"C:\My Tools\n3mc-free-codex-hook.exe"'}
    old_stop = {"type": "command", "command": r"C:\Tools\N3MC-FREE-CODEX-STOP-HOOK.EXE"}
    others = [
        {"type": "command", "command": r"C:\Tools\n3mc-pro-codex-hook.exe"},
        {"type": "command", "command": r"C:\Tools\python.exe -I -m n3memorycore_pro.codex_entry --prompt"},
    ]
    target.write_text(json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [old_prompt, *others]}],
        "Stop": [{"hooks": [old_stop]}],
    }}), encoding="utf-8")
    monkeypatch.setattr(sys, "executable", r"C:\My Tools\O'Brien\python.exe")
    monkeypatch.setattr(codex_install.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    assert codex_install.register_hooks() == (target, True)
    hooks = json.loads(target.read_text(encoding="utf-8"))["hooks"]
    for event, flag in codex_install.EVENT_FLAGS.items():
        handlers = hooks[event][0]["hooks"]
        assert handlers[0]["command"] == codex_install.handler_command(flag)
        assert codex_install._owns_handler(handlers[0], flag)
        assert handlers[1:] == (others if event == "UserPromptSubmit" else [])
    assert codex_install.register_hooks() == (target, False)


def test_windows_hook_with_spaces():
    exe = r"C:\A B\it's\python.exe"
    cmd = codex_install.handler_command("--prompt", exe, windows=True)
    assert "& 'C:\\A B\\it''s\\python.exe' -I -m" in base64.b64decode(cmd.split()[-1]).decode("utf-16le")


def test_init_keeps_registry_when_isolated_import_fails(monkeypatch, capsys):
    registry = codex_install.hooks_path()
    original = b'{"hooks": {}}'
    registry.write_bytes(original)

    def run(argv, **kwargs):
        assert argv == [sys.executable, "-I", "-c", f"import {codex_install.MODULE}"]
        assert kwargs["timeout"] == 60
        assert kwargs["stdin"] == kwargs["stdout"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(codex_install.subprocess, "run", run)
    assert nm.main(["--init"]) == 1
    assert registry.read_bytes() == original
    assert "virtual environment" in capsys.readouterr().err


@pytest.mark.parametrize("reply", ["Off the record, I would pick option B.", "Don't save this."])
def test_stop_keeps_refusal_wording_in_assistant_reply(reply, monkeypatch):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    assert emit("Stop", reply) == 0
    assert len(Path(nm.AUDIT_LOG).read_text(encoding="utf-8").splitlines()) == 1
    with closing(database.get_connection(nm.DB_PATH)) as conn:
        assert [r["content"] for r in database.get_memories_by_turn_id(conn, "t")] == [f"[claude] {reply}"]


def test_english_user_refusal_still_excludes_both_hooks():
    assert emit("UserPromptSubmit", "Don't save this.") == 0
    assert emit("Stop", "A normal reply.") == 0
    assert not Path(nm.AUDIT_LOG).exists() and not Path(nm.DB_PATH).exists()


@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("invalid_response", [False, True])
def test_stop_contacts_failing_save_server_once(monkeypatch, paths, connected, invalid_response):
    cfg = nm._load_config()
    if connected:
        cfg.update(connect_server_root=str(paths["tmp"]), connect_server_port=18525)
        monkeypatch.setattr(nm, "_load_config", lambda: cfg)
        monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["tmp"])})
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)
    calls = []

    def post(endpoint, body, port=None):
        calls.append(endpoint)
        if invalid_response:
            return {"status": "ok", "count": True}
        raise TimeoutError

    monkeypatch.setattr(nm, "_post", post)
    assert emit("Stop", "これは長い返答です。" * 400) == int(connected)
    assert calls == ["/buffer"]
    if connected:
        assert not Path(nm.DB_PATH).exists()
    else:
        with closing(database.get_connection(nm.DB_PATH)) as conn:
            assert len(database.get_memories_by_turn_id(conn, "t")) == 11


def test_excluded_stop_prunes_old_markers_once_daily():
    exclusion.mark("s", "t")
    current = Path(exclusion.marker_path("s", "t"))
    old = Path(exclusion.marker_path("s", "expired"))

    def make_expired():
        old.touch()
        past = time.time() - 31 * 86400
        os.utime(old, (past, past))

    make_expired()
    assert emit("Stop", "Excluded reply.") == 0
    assert current.exists() and not old.exists()
    make_expired()
    assert emit("Stop", "Excluded retry.") == 0
    assert current.exists() and old.exists()
    assert not Path(nm.AUDIT_LOG).exists()
    assert nm.cmd_stop() == 0
    assert current.exists() and not old.exists()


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


@pytest.mark.parametrize("via_hook", [True, False])
def test_stop_prunes_only_expired_audit_receipts(paths, via_hook):
    shard = paths["mem"] / "audit_seen" / "ab"
    shard.mkdir(parents=True)
    expired, current, unrelated = shard / ("a" * 62), shard / ("b" * 62), shard / "notes"
    for path in (expired, current, unrelated):
        path.touch()
    past = time.time() - 31 * 86400
    for path in (expired, unrelated):
        os.utime(path, (past, past))
    if via_hook:
        assert emit("Stop", "") == emit("Stop", "") == 0
        assert len((paths["mem"] / "audit.log").read_text(encoding="utf-8").splitlines()) == 1
    else:
        assert nm.cmd_stop() == 0
    assert not expired.exists()
    assert current.exists() and unrelated.exists()


def test_busy_audit_lock_warns_and_both_hooks_still_save(monkeypatch, paths, capsys):
    lock = paths["mem"] / "audit.lock"
    lock.touch()
    monkeypatch.setattr(nm, "BUSY_AUDIT_SECONDS", 0)
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    monkeypatch.setattr(nm, "_search_output", lambda *args, **kwargs: "test search output")
    assert emit("UserPromptSubmit", "test prompt") == 0
    prompt = capsys.readouterr()
    output = json.loads(prompt.out)
    assert output["hookSpecificOutput"]["additionalContext"] == "test search output"
    assert "audit could not be written" in output["systemMessage"] and prompt.err
    assert emit("Stop", "test reply") == 0
    stop = capsys.readouterr()
    assert "audit could not be written" in stop.err
    assert "Stop audit could not be written" in json.loads(stop.out)["systemMessage"]
    with nm.contextlib.closing(nm.get_connection(nm.DB_PATH)) as conn:
        assert [r["content"] for r in nm.get_memories_by_turn_id(conn, "t")] == [
            "[user] test prompt", "[claude] test reply",
        ]
    assert lock.exists()
    assert not (paths["mem"] / "audit.log").exists()


@pytest.mark.parametrize("via_hook", [True, False])
def test_audit_rotates_only_above_50_mib(paths, via_hook):
    audit = paths["mem"] / "audit.log"
    backup = paths["mem"] / "audit.log.1"
    backup.write_bytes(b"older audit")
    with audit.open("wb") as stream:
        stream.truncate(50 * 1024 * 1024)
    assert nm.cmd_stop() == 0
    assert audit.stat().st_size == 50 * 1024 * 1024
    assert backup.read_bytes() == b"older audit"
    with audit.open("ab") as stream:
        stream.write(b"x")
    if via_hook:
        assert emit("Stop", "") == 0
        row = json.loads(audit.read_text(encoding="utf-8"))
        assert set(row) == {"ts", "hook", "raw", "payload"}
        assert row["hook"] == "Stop" and row["payload"]["last_assistant_message"] == ""
        assert json.loads(row["raw"]) == row["payload"]
    else:
        assert nm.cmd_stop() == 0
        assert not audit.exists()
    assert backup.stat().st_size == 50 * 1024 * 1024 + 1
    with backup.open("rb") as stream:
        stream.seek(-1, os.SEEK_END)
        assert stream.read() == b"x"


@pytest.mark.parametrize("setting", ["connect_server_port", "connect_server_root"])
def test_partial_connect_settings_stay_standalone_and_warn(setting, paths):
    selected = 18525 if setting.endswith("_port") else str(paths["tmp"])
    config = paths["data"] / "config.json"
    config.write_text(json.dumps({"server_port": 18690, setting: selected}), encoding="utf-8")
    assert nm._connected_target(nm._load_config()) is None
    notices = json.loads(Path(nm.NOTICES_FILE).read_text(encoding="utf-8"))
    assert "connection_incomplete" in notices
    full_config = dict(nm._load_config(), connect_server_root=str(paths["tmp"]), connect_server_port=18525)
    assert nm._connected_target(full_config) == (18525, str(paths["tmp"]))
    assert "connection_incomplete" not in json.loads(Path(nm.NOTICES_FILE).read_text(encoding="utf-8"))


def test_prompt_and_stop_keep_unicode_emoji_and_inline_code(monkeypatch, paths):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    prompt, reply = "日本語🙂 \x60query\x60", "応答👩‍💻 \x60answer\x60"
    assert emit("UserPromptSubmit", prompt) == 0
    assert emit("Stop", reply) == 0
    with nm.contextlib.closing(nm.get_connection(nm.DB_PATH)) as conn:
        rows = nm.get_memories_by_turn_id(conn, "t")
    assert [row["content"] for row in rows] == [f"[user] {prompt}", f"[claude] {reply}"]
    assert {row["agent_name"] for row in rows} == {"codex"}
    assert {row["session_id"] for row in rows} == {"s"}
    assert {row["owner_id"] for row in rows} == {nm._load_config()["owner_id"]}
    entries = [json.loads(line) for line in (paths["mem"] / "audit.log").read_text(encoding="utf-8").splitlines()]
    assert [entries[0]["payload"]["prompt"], entries[1]["payload"]["last_assistant_message"]] == [prompt, reply]


@pytest.mark.parametrize("error", [http.client.BadStatusLine("broken"), http.client.IncompleteRead(b"")])
def test_http_protocol_error_uses_standalone_fallback_and_reports_failures(error, cfg, monkeypatch, capsys):
    def bad_response(*args, **kwargs):
        raise error

    monkeypatch.setattr(nm, "_post", bad_response)
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)
    assert nm._save_record("synthetic test record", cfg, True, turn_id="t") == ("ok", None)
    nm._hook_repair()
    assert "memory search unavailable" in nm._search_output("test query", cfg, True)
    assert nm.cmd_repair() == 1
    target = (18690, str(Path(nm.HOME_DIR)))
    monkeypatch.setattr(nm, "_health", lambda port: {"root": target[1]})
    assert nm._save_record("connected test record", cfg, False, turn_id="t", target=target) == ("error", None)
    with nm.contextlib.closing(nm.get_connection(nm.DB_PATH)) as conn:
        assert [row["content"] for row in nm.get_memories_by_turn_id(conn, "t")] == ["synthetic test record"]
    err = capsys.readouterr().err
    assert "pre-search repair could not finish" in err
    assert "--repair failed" in err
    assert "could not save to the verified connected memory server" in err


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


@pytest.mark.parametrize("text,expected", [
    ("interface LoginForm { email: string; password: string; }", False),
    ("the password: required field is missing", False),
    ("api_key: string in the OpenAPI schema", False),
    ('{"password":"required"}', False),
    ("password: `REQUIRED`", False),
    ("password: 'Required'", False),
    ("password: 'reqUIred'", True),
    ("password: 'required1'", True),
    ("password: 'required!'", True),
    ("password = getpass.getpass()", False),
    ("secret = generate_token()", False),
    ("api_key=settings.API_KEY", False),
    ("self.password = password", False),
    ("secret: boolean", False),
    ("Use the bearer authentication-middleware for this route.", False),
    ("password = os.environ['DB_PASSWORD']", False),
    ("api_key = xxxxxx", False),
    ("API key: 環境変数から読みます", False),
    ("password=hunter2secret", True),
    ("password: correcthorsebattery", False),
    ("password: 'correcthorsebattery'", True),
    ("Authorization: Bearer abcdefghijklmnop123456", True),
    ("-----BEGIN OPENSSH PRIVATE KEY-----", True),
    ("ghp_" + "SyntheticOnly1234567890", True),
])
def test_credential_pattern_boundaries(text, expected):
    assert exclusion.has_secrets(text) is expected


def test_sk_token_requires_a_digit():
    assert not exclusion.has_secrets("We use sk-learn-compatible-wrappers here.")
    assert exclusion.has_secrets("sk-syntheticfixtureabcdef1234")


@pytest.mark.parametrize("text,expected", [
    ("パスワードは平文でDBに保存しないでください。ハッシュ化してください。", False),
    ("ユーザーの入力は記憶しないでください。セッションごとに破棄します。", False),
    ("Don't save this, write it to stdout instead.", False),
    ("This API is off the record in the docs, how do I call it?", False),
    ("この関数は結果を保存しないで返すように直して", False),
    ("「これは保存しないでください。」と表示する仕様です。", False),
    ("これは保存しないでください。", True),
    ("これを記録しないでください", True),
    ("この内容は保存しないでください", True),
    ("一時ファイルの保存は不要です。メモリ上で処理してください。", False),
    ("Why does the hook never save the reply when the server is down?", False),
    ("この会話の保存はやめてください", True),
    ("保存しないでください。", True),
    ("Don't save this.", True),
    ("Do not save this conversation.", True),
    ("Please don’t save this reply", True),
    ("Some text\u2029Please don’t save this reply", True),
    ("前置き\u0085この会話の保存はやめてください", True),
    ("Off the record, please answer this.", True),
])
def test_explicit_save_refusal_boundaries(text, expected):
    assert exclusion.is_save_refusal(text) is expected


@pytest.mark.parametrize("connected", [False, True])
def test_japanese_refusal_skips_both_hooks_then_next_turn_is_saved(connected, paths, monkeypatch, capsys):
    cfg = nm._load_config()
    if connected:
        cfg.update(connect_server_root=str(paths["tmp"]), connect_server_port=18525)
        monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    operations = []
    monkeypatch.setattr(nm, "_ensure_server_for_save", lambda *_: False)

    def health(port):
        operations.append("health")
        return {"root": str(paths["tmp"])}

    def post(endpoint, body, port=None):
        operations.append(endpoint)
        if endpoint == "/search":
            return {"results": []}
        assert endpoint == "/buffer"
        assert body["turn_id"] == "next"
        # Model the verified server's storage with a separate real SQLite database.
        with closing(database.get_connection(str(paths["tmp"] / "remote.db"))) as conn:
            database.init_db(conn)
            database.insert_memory(conn, str(len(operations)), body["content"],
                                   "2026-12-06", "codex", turn_id=body["turn_id"])
        return {"status": "ok", "count": 1}

    if connected:
        monkeypatch.setattr(nm, "_health", health)
        monkeypatch.setattr(nm, "_post", post)
    with monkeypatch.context() as excluded:
        def unexpected(*args, **kwargs):
            pytest.fail("an excluded event reached configuration, audit, search or storage")
        excluded.setattr(nm, "_load_config", unexpected)
        for event, body in [("UserPromptSubmit", "これは保存しないでください。"), ("Stop", "非保存の応答")]:
            assert emit(event, body) == 0
            assert json.loads(capsys.readouterr().out)["systemMessage"] == exclusion.EXCLUDED_NOTICE
    assert operations == []
    assert not Path(nm.AUDIT_LOG).exists()
    assert not Path(nm.DB_PATH).exists()
    assert not (paths["tmp"] / "remote.db").exists()

    assert emit("UserPromptSubmit", "通常の発言", turn_id="next") == 0
    assert emit("Stop", "通常の応答", turn_id="next") == 0
    audit = [json.loads(line)["payload"]["turn_id"]
             for line in Path(nm.AUDIT_LOG).read_text(encoding="utf-8").splitlines()]
    assert audit == ["next", "next"]
    db_path = paths["tmp"] / "remote.db" if connected else nm.DB_PATH
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT turn_id, content FROM memories ORDER BY rowid").fetchall() == [
            ("next", "[user] 通常の発言"), ("next", "[claude] 通常の応答"),
        ]


@pytest.mark.parametrize("text,extra", [
    ('{"api_key":"syntheticalphabetic"}', {}),
    ("API key = `syntheticalphabetic`", {}),
    ("normal", {"metadata": {"nested": {"password": "syntheticalphabetic"}}}),
])
def test_quoted_credentials_skip_both_events_before_audit_search_and_save(text, extra, paths, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("an excluded event reached audit, search or storage")

    monkeypatch.setattr(codex_entry, "_audit_once", unexpected)
    monkeypatch.setattr(nm, "_search_output", unexpected)
    monkeypatch.setattr(nm, "_save_record", unexpected)
    assert emit("UserPromptSubmit", text, **extra) == 0
    assert "systemMessage" in json.loads(capsys.readouterr().out)
    assert emit("Stop", "otherwise harmless response") == 0
    assert "systemMessage" in json.loads(capsys.readouterr().out)
    assert not (paths["mem"] / "audit.log").exists()
    assert not Path(nm.DB_PATH).exists()


@pytest.mark.parametrize("fields", [{"thread_id": "wrong"}, {"turn_id": ""}, {"session_id": None},
                                     {"hook_event_name": "Stop"}])
def test_invalid_event_has_no_side_effects(fields, paths):
    assert emit("UserPromptSubmit", "sample", **fields) == 1
    assert not (paths["mem"] / "audit.log").exists()


@pytest.mark.parametrize("fields", [
    '"prompt":"password: syntheticTestOnly123","prompt":"ordinary text"',
    '"prompt":"ordinary text","metadata":{"password":"syntheticTestOnly123","password":"required"}',
    r'"prompt":"ordinary text","metadata":{"passw\ud800ord":"syntheticTestOnly123","password":"required"}',
    '"prompt":"ordinary text","metadata":{"duration":NaN}',
    '"prompt":"ordinary text","metadata":{"duration":1e999}',
])
def test_ambiguous_or_nonfinite_json_never_reaches_audit_search_or_save(fields, paths, capsys):
    raw = '{"session_id":"session","turn_id":"turn",' + fields + '}'
    assert codex_entry.handle("UserPromptSubmit", io.StringIO(raw)) == 1
    captured = capsys.readouterr()
    assert not captured.out and "invalid UserPromptSubmit input" in captured.err
    assert "syntheticTestOnly123" not in captured.err
    assert not (paths["mem"] / "audit.log").exists()
    assert not Path(nm.DB_PATH).exists()


@pytest.mark.parametrize("session,thread", [("s", None), (None, "s")])
def test_null_session_or_thread_uses_other_id(session, thread, monkeypatch):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: False)
    assert emit("UserPromptSubmit", "example", session_id=session, thread_id=thread) == 0
    assert emit("Stop", "reply", session_id=session, thread_id=thread) == 0
    with nm.contextlib.closing(nm.get_connection(nm.DB_PATH)) as conn:
        rows = nm.get_memories_by_turn_id(conn, "t")
    assert [(row["session_id"], row["content"]) for row in rows] == [
        ("s", "[user] example"), ("s", "[claude] reply"),
    ]


@pytest.mark.parametrize("fields", [
    {"session_id": None, "thread_id": None}, {"turn_id": None},
    {"session_id": "", "thread_id": "s"}, {"thread_id": " "}, {"thread_id": 123},
])
def test_invalid_null_empty_or_nonstring_ids_are_not_audited(fields, paths):
    assert emit("UserPromptSubmit", "example", **fields) == 1
    assert not (paths["mem"] / "audit.log").exists()
    assert not Path(nm.DB_PATH).exists()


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


@pytest.mark.parametrize("body", ["", "  \t", None])
def test_blank_body_audits_without_search_or_db_write(body, monkeypatch, paths):
    def unexpected(*args, **kwargs):
        pytest.fail("blank body reached lookup or storage")
    monkeypatch.setattr(nm, "_load_config", unexpected)
    assert emit("UserPromptSubmit", body) == 0
    assert emit("Stop", body) == 0
    assert not Path(nm.DB_PATH).exists()
    lines = (paths["mem"] / "audit.log").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["hook"] for line in lines] == ["UserPromptSubmit", "Stop"]


@pytest.mark.parametrize("online", [True, False])
def test_connected_search_and_both_roles_never_use_local_db(online, monkeypatch, paths, capsys):
    cfg = dict(nm._load_config(), connect_server_root=str(paths["tmp"]), connect_server_port=18525)
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    operations = []

    def health(port):
        operations.append(("health", port))
        return {"root": str(paths["tmp"]), "code_version": "older version"} if online else None

    def post(endpoint, body, port=None):
        operations.append((endpoint, port))
        if endpoint == "/search":
            return {"results": [{"content": "previous test record", "score": 0.9, "timestamp": "2026-12-01"}]}
        assert endpoint == "/buffer"
        assert {k: body[k] for k in ("session_id", "turn_id", "agent_name", "local_id")} == {
            "session_id": "s", "turn_id": "t", "agent_name": "codex", "local_id": cfg["local_id"],
        }
        assert "owner_id" not in body
        return {"status": "ok", "count": 1}

    def unexpected(*args, **kwargs):
        pytest.fail("connected mode tried to start or shut down a server or write to the local DB")

    monkeypatch.setattr(nm, "_health", health)
    monkeypatch.setattr(nm, "_post", post)
    for name in ("ensure_server", "_request_shutdown", "_buffer_direct"):
        monkeypatch.setattr(nm, name, unexpected)
    assert emit("UserPromptSubmit", "test prompt") == 0
    result = json.loads(capsys.readouterr().out)
    assert emit("Stop", "test reply") == (0 if online else 1)
    assert not Path(nm.DB_PATH).exists()
    assert len((paths["mem"] / "audit.log").read_text(encoding="utf-8").splitlines()) == 2
    if online:
        assert "previous test record" in result["hookSpecificOutput"]["additionalContext"]
        assert operations == [(op, 18525) for op in ("health", "/search", "health", "/buffer", "health", "/buffer")]
    else:
        assert "systemMessage" in result
        assert operations == [("health", 18525)] * 3


def test_foreign_target_is_never_used(monkeypatch, paths):
    cfg = dict(nm._load_config(), connect_server_root=str(paths["tmp"]), connect_server_port=18525)
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["home"])})
    monkeypatch.setattr(nm, "_post", lambda *a, **k: pytest.fail("foreign root"))
    assert emit("Stop", "ok") == 1
    assert not (paths["mem"] / "n3memory.db").exists()


def test_invalid_project_path_keeps_connected_search_and_save(monkeypatch, paths, capsys):
    cfg = dict(nm._load_config(), connect_server_port=18525, connect_server_root=str(paths["tmp"]))
    monkeypatch.setattr(nm, "_load_config", lambda: cfg)
    monkeypatch.setattr(nm, "_health", lambda port: {"root": str(paths["tmp"])})
    calls = []

    def post(path, body, **kwargs):
        calls.append((path, body))
        if path == "/search":
            return {"results": [{"content": "stored answer", "score": 0.9, "timestamp": "2026-12-01"}]}
        return {"status": "ok", "count": 1}

    monkeypatch.setattr(nm, "_post", post)
    assert emit("UserPromptSubmit", "test query", cwd="folder\0invalid") == 0
    output = json.loads(capsys.readouterr().out)
    assert "stored answer" in output["hookSpecificOutput"]["additionalContext"]
    assert [path for path, _ in calls] == ["/search", "/buffer"]
    assert "project" not in calls[1][1]
    assert "systemMessage" not in output


def test_unexpected_save_exception_still_returns_recalled_context(monkeypatch, capsys):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)
    monkeypatch.setattr(nm, "_post", lambda *a, **k: {
        "results": [{"content": "stored answer", "score": 0.9, "timestamp": "2026-12-01"}],
    })

    def fail_save(*args, **kwargs):
        raise OSError("test storage failure")

    monkeypatch.setattr(nm, "_save_record", fail_save)
    assert emit("UserPromptSubmit", "test query") == 0
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert "stored answer" in output["hookSpecificOutput"]["additionalContext"]
    assert output["systemMessage"] == nm.FATAL_WARNING
    assert "OSError" in captured.err


def test_search_render_failure_still_saves_prompt(monkeypatch, capsys):
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)
    saved = []

    def post(path, body, **kwargs):
        if path == "/buffer":
            saved.append(body)
        return {"status": "ok", "results": []}

    def fail_render(*args, **kwargs):
        raise RuntimeError("renderer failure")

    monkeypatch.setattr(nm, "_post", post)
    monkeypatch.setattr(nm, "render_memory_context", fail_render)
    assert emit("UserPromptSubmit", "test query") == 0
    output = json.loads(capsys.readouterr().out)
    assert "memory search unavailable" in output["hookSpecificOutput"]["additionalContext"]
    assert [(row["content"], row["turn_id"]) for row in saved] == [("[user] test query", "t")]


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
            return {"status": "ok", "count": 1 if path == "/buffer" else 0}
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


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop"])
def test_server_preparation_exception_preserves_hook_text(event, conn, monkeypatch, capsys):
    def inaccessible(cfg):
        raise PermissionError("the server configuration could not be inspected")

    monkeypatch.setattr(nm, "ensure_server", inaccessible)
    assert emit(event, "keep this despite a server preparation error") == 0
    captured = capsys.readouterr()
    assert "PermissionError" in captured.err and nm.FATAL_WARNING not in captured.err
    if event == "UserPromptSubmit":
        context = json.loads(captured.out)["hookSpecificOutput"]["additionalContext"]
        assert "memory search unavailable" in context and "PermissionError" in context
        prefix = "[user]"
    else:
        assert captured.out == ""
        prefix = "[claude]"
    assert [row["content"] for row in nm.get_memories_by_turn_id(conn, "t")] == [
        f"{prefix} keep this despite a server preparation error",
    ]


@pytest.mark.parametrize("mode", ["partial_hit", "partial_empty", "unavailable"])
def test_lookup_failures_reach_cli_and_codex(conn, fake_model, monkeypatch, capsys, mode):
    if mode == "partial_hit":
        add(conn, "telescope in the observatory")

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("internal diagnostic")

    monkeypatch.setattr(processor, "embed_query", broken)
    monkeypatch.setattr(processor, "search_fts_bigram", broken)
    if mode == "unavailable":
        monkeypatch.setattr(processor, "search_fts", broken)
    monkeypatch.setattr(nm, "ensure_server", lambda cfg: True)

    def post(path, body, **kwargs):
        if path == "/search":
            return nm.api_search(nm.SearchRequest(**body))
        if path == "/buffer":
            return nm.api_buffer(nm.BufferRequest(**body))
        assert path == "/repair"
        return {"status": "ok", "count": 0}

    monkeypatch.setattr(nm, "_post", post)
    assert nm.cmd_search("telescope") == 0
    cli = capsys.readouterr().out
    assert emit("UserPromptSubmit", "telescope") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert context == cli
    if mode == "unavailable":
        assert "memory search unavailable" in context
    else:
        assert "Memory search used only the available sources" in context
        if mode == "partial_hit":
            assert "telescope in the observatory" in context
        else:
            assert "No matches from the available search sources" in context
    assert "No relevant memories found" not in context
    assert "internal diagnostic" not in context
    assert [row["content"] for row in nm.get_memories_by_turn_id(conn, "t")] == ["[user] telescope"]
