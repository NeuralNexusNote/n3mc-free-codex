"""Connected mode contract with a disposable target and no loopback traffic."""

import json

import pytest

from n3memorycore_free_codex import exclusion, n3memory, paths
from test_codex_hooks import send


def notices():
    return paths._notices()


@pytest.fixture
def connected(config, isolated, monkeypatch):
    root = str(isolated / "target")
    cfg = dict(config, connect_server_port=19002, connect_server_root=root)
    paths.CONFIG_FILE.write_bytes(paths.json_bytes(cfg))
    requests = []

    def get(port, endpoint, timeout):
        assert (port, endpoint, timeout) == (19002, "/health", 5)
        requests.append((endpoint, None))
        return {"root": root, "code_version": "different"}

    def post(port, endpoint, body, timeout):
        assert port == 19002
        requests.append((endpoint, body))
        if endpoint == "/search":
            return {"results": []}
        assert endpoint == "/buffer"
        return {"status": "ok", "count": 1}

    monkeypatch.setattr(n3memory, "_get", get)
    monkeypatch.setattr(n3memory, "_post", post)
    return requests


@pytest.fixture
def exchange(connected):
    assert send("UserPromptSubmit", "Where is the survey desk?") == 0
    assert send("Stop", "The survey desk is in Juniper Hall.") == 0
    return connected


class TestConnectConfig:
    def test_default_is_standalone(self, config):
        assert n3memory.connected_target(config) is None
        assert "connection_incomplete" not in notices()

    def test_one_key_only_is_standalone_with_notice(self, config):
        assert n3memory.connected_target(dict(config, connect_server_port=19002)) is None
        assert "connection_incomplete" in notices()

    def test_invalid_values_are_standalone_with_notice(self, config, isolated):
        for port, root in [(True, str(isolated / "target")), (19002, "relative"), (65536, str(isolated / "target"))]:
            assert n3memory.connected_target(dict(config, connect_server_port=port, connect_server_root=root)) is None
            assert "connection_incomplete" in notices()

    def test_own_root_is_standalone_with_notice(self, config):
        assert n3memory.connected_target(dict(config, connect_server_port=19002, connect_server_root=str(paths.HOME_DIR))) is None
        assert "connection_incomplete" in notices()

    def test_notice_cleared_when_valid(self, config, isolated):
        cfg = dict(config, connect_server_port=19002)
        assert n3memory.connected_target(cfg) is None
        cfg["connect_server_root"] = str(isolated / "target")
        assert n3memory.connected_target(cfg).connected
        assert "connection_incomplete" not in notices()


class TestConnectedSaveSearch:
    def test_search_and_save_go_to_target(self, exchange):
        assert n3memory.main(["--search", "survey desk"]) == 0
        assert n3memory.main(["--buffer", "manual record"]) == 0
        assert [path for path, _ in exchange] == [
            "/health", "/search", "/health", "/buffer", "/health", "/buffer",
            "/health", "/search", "/health", "/buffer",
        ]

    def test_save_body_has_ids_without_owner(self, exchange, config):
        saves = [body for path, body in exchange if path == "/buffer"]
        assert len(saves) == 2
        for body in saves:
            assert body["session_id"] == "thread" and body["turn_id"] == "turn"
            assert body["agent_name"] == "codex" and body["local_id"] == config["local_id"]
            assert "owner_id" not in body

    def test_own_db_not_written(self, exchange):
        assert not paths.DB_PATH.exists()

    def test_audit_log_still_written(self, exchange):
        rows = [json.loads(line) for line in paths.AUDIT_LOG.read_bytes().splitlines()]
        assert [row["hook"] for row in rows] == ["UserPromptSubmit", "Stop"]


class TestConnectedUnavailable:
    def test_no_answer_no_fallback(self, connected, monkeypatch, capsys):
        def disconnected(*args):
            raise OSError("target unavailable")

        monkeypatch.setattr(n3memory, "_get", disconnected)
        self._check_unavailable(connected, capsys)

    def test_root_mismatch_no_fallback(self, connected, monkeypatch, capsys):
        monkeypatch.setattr(n3memory, "_get", lambda *args: {"root": str(paths.HOME_DIR)})
        self._check_unavailable(connected, capsys)

    def _check_unavailable(self, requests, capsys):
        assert send("UserPromptSubmit", "Where is the survey desk?") == 0
        assert "memory search unavailable" in capsys.readouterr().out
        assert not requests and not paths.DB_PATH.exists()
        assert "shared_server_unavailable" in notices()
        assert b"Where is the survey desk?" in paths.AUDIT_LOG.read_bytes()


class TestConnectedNoManagement:
    def test_never_starts_or_stops_target(self, exchange):
        assert n3memory.main(["--stop"]) == 0
        assert all(path in {"/health", "/search", "/buffer"} for path, _ in exchange)

    def test_local_commands_refused(self, connected, capsys):
        for command in ("--repair", "--reembed"):
            assert n3memory.main([command]) == 1
        assert capsys.readouterr().err.count("it is not available while connect_server_port") == 2
        assert not connected


def test_connected_refusal_never_audits_searches_or_saves(connected, capsys):
    assert send("UserPromptSubmit", "これは保存しないでください。", turn="excluded") == 0
    assert send("Stop", "Excluded reply.", turn="excluded") == 0
    assert [json.loads(line)["systemMessage"] for line in capsys.readouterr().out.splitlines()] == [
        exclusion.EXCLUDED_NOTICE, exclusion.EXCLUDED_NOTICE,
    ]
    assert not connected and not paths.AUDIT_LOG.exists() and not paths.DB_PATH.exists()
    assert send("UserPromptSubmit", "Ordinary prompt.", turn="next") == 0
    assert send("Stop", "Ordinary reply.", turn="next") == 0
    assert [body["turn_id"] for endpoint, body in connected if endpoint == "/buffer"] == ["next", "next"]
