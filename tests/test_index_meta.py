"""Verify persisted index rules, batch budgets and re-embedding preflight."""


import json

import pytest

from n3memorycore_free_codex import exclusion, n3memory, paths
from n3memorycore_free_codex.core import database as db, processor
from test_codex_hooks import offline, send


def test_repair_reports_distinct_changed_memory_rows(config, connection, vectors):
    n3memory.save_record("[claude] new spelling", config)
    connection.execute("UPDATE memories_fts SET content='old index'")
    assert n3memory.run_repair(connection, config) == 1
    assert db.get_meta(connection, "fts_text_rules") == "3"
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 1


@pytest.mark.parametrize("stoppable", [True, False])
def test_reembed_checks_owned_server_started_on_previous_port(config, connection, vectors, monkeypatch, capsys, stoppable):
    n3memory.save_record("record on a changed port", config)
    process = object()
    previous_port = config["server_port"] + 1
    old_server = {"root": str(paths.HOME_DIR), "pid": 361}
    stopped = []
    def health(port):
        if port == previous_port and not (stopped and stoppable):
            return old_server
        return None
    def stop(port, response):
        stopped.append((port, response))
        return stoppable
    monkeypatch.setattr(n3memory, "_pid", lambda: 361)
    monkeypatch.setattr(n3memory, "_process", lambda pid: process if pid == 361 else None)
    monkeypatch.setattr(n3memory, "_other_ports", lambda found, port: {previous_port} if found is process else set())
    monkeypatch.setattr(n3memory, "health", health)
    monkeypatch.setattr(n3memory, "stop_owned", stop)
    assert n3memory.main(["--reembed"]) == (0 if stoppable else 1)
    assert stopped == [(previous_port, old_server)]
    output = capsys.readouterr()
    assert ("Re-embedded 1 record(s)" in output.out) == stoppable
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == int(stoppable)
    if not stoppable:
        assert "could not be stopped" in output.err
        assert db.get_meta(connection, "reembed_cursor") is None


def test_recorded_server_port_survives_unavailable_socket_table(config):
    class Process:
        pid = 361

        def net_connections(self, kind):
            raise RuntimeError("socket table unavailable")

    previous_port = config["server_port"] + 1
    metadata = paths.PID_FILE.with_suffix(".port.json")
    metadata.write_bytes(paths.json_bytes({"pid": 361, "port": previous_port}))
    assert n3memory._other_ports(Process(), config["server_port"]) == {previous_port}
    metadata.write_bytes(paths.json_bytes({"pid": 999, "port": previous_port}))
    assert n3memory._other_ports(Process(), config["server_port"]) == set()


class TestExclusion:
    @pytest.mark.parametrize("text", [
        "この会話の保存はやめてください", "覚えないでください", "Please don’t save this reply", "off the record: the plan",
        "Please do not save this conversation.", "これは記録しないでください",
        "first line Don't save this message", "これはオフレコでお願いします", "ここだけの話だけど、",
        "Don't remember this, please.", "Please don't save this conversation in your memory.",
        "これを保存しないで、次の質問ですが",
    ])
    def test_refusals_are_detected(self, text):
        assert exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "この関数は結果を保存しないで返すように直して", "Why does the hook never save the reply when the server is down?",
        "保存の仕組みを教えて", "How do I stop saving files twice?", "ok",
        "オフレコの判定の正規表現を直して", "『ここだけの話』という表現の意味は？", "Explain what 'off the record' means",
        "What does off the record mean?", "それを保存しないで、メモリ上で処理するように直して",
        "In the test, do not save it to disk; use a temp dir.", "Don't log anything to stdout in the hook.",
        "メッセージの記録はしないでほしい、とユーザーに言われたらどう判定する？",
        "Don't save it to the repo, add it to .gitignore.",
    ])
    def test_ordinary_text_is_not_a_refusal(self, text):
        assert not exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "-----BEGIN RSA PRIVATE KEY-----", "token sk" + "-abcdefghijklmnopqrstuvwxyz123456", "ghp_" + "a1" * 15,
        "AKIA" + "ABCDEFGHIJKLMNOP", "Authorization: Bearer abcdefghijklmnop1234567890", 'api_key = "Abc123xyz"',
        '{"password": "Zk3!rt9"}', "パスワード: abc12345", "secret=`s3cr3tValue`", "access_token: AbCdEf",
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY", "DB_PASSWORD=hunter2xyz",
    ])
    def test_credentials_are_detected(self, text):
        assert exclusion.has_credential(text)

    @pytest.mark.parametrize("text", [
        "the password: required field is missing", "api_key: string in the OpenAPI schema", "export KEY=$API_KEY",
        'password = "xxxxxx"', "API key: 環境変数から読みます", "password: ${DB_PASSWORD}", "ok", "Bearer token",
        "secret_access_key: required", "the secret access key is rotated monthly",
        'api_key = os.getenv("OPENAI_API_KEY")', "token = System.getenv(\"TOKEN\")", "secret: $env:MY_SECRET",
    ])
    def test_not_credentials(self, text):
        assert not exclusion.has_credential(text)

    def test_a_reply_is_dropped_only_for_a_credential(self, offline, capsys):
        content = "Don't save it to the repo; add it to .gitignore. This is off the record."
        assert send("Stop", content, turn="permitted") == 0
        assert send("Stop", 'api_key = "Abc123xyz"', turn="secret") == 0
        assert json.loads(capsys.readouterr().out)["systemMessage"] == exclusion.EXCLUDED_NOTICE
        with n3memory.open_existing() as conn:
            assert [row["content"] for row in db.get_all_memories(conn)] == ["[claude] " + content]

    def test_refused_turn_is_excluded_everywhere(self, capsys):
        assert send("UserPromptSubmit", "この会話の保存はやめてください") == 0
        assert send("Stop", "reply to refused") == 0
        assert exclusion.is_marked("thread", "turn")
        assert not paths.DB_PATH.exists() and not paths.AUDIT_LOG.exists()
        assert all(json.loads(line)["systemMessage"] == exclusion.EXCLUDED_NOTICE
                   for line in capsys.readouterr().out.splitlines())

    def test_credential_in_another_event_field_excludes_the_turn(self, capsys):
        assert send("UserPromptSubmit", "hello", metadata={"password": "Abc123xyz!"}) == 0
        assert json.loads(capsys.readouterr().out)["systemMessage"] == exclusion.EXCLUDED_NOTICE
        assert not paths.DB_PATH.exists() and not paths.AUDIT_LOG.exists()

    def test_reply_with_a_credential_is_not_saved(self, offline):
        assert send("UserPromptSubmit", "hello") == 0
        assert send("Stop", "password: Abc123xyz9") == 0
        with n3memory.open_existing() as conn:
            assert [row["content"] for row in db.get_all_memories(conn)] == ["[user] hello"]
