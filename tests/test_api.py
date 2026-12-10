"""Exercise the HTTP contracts using a disposable database."""

import json
import os
from pathlib import Path
import shlex
import socket
import sqlite3
import subprocess
import time
from urllib.request import ProxyHandler, Request, build_opener

import pytest
import sqlite_vec
from fastapi.testclient import TestClient
from test_distribution import installed

from n3memorycore_free_codex import n3memory, paths
from n3memorycore_free_codex.core import database, processor


def test_health_has_data_root_code_hash_and_pid(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["root"] == str(paths.HOME_DIR)
    assert body["code_version"] == paths.compute_code_version(paths.CONFIG_FILE.read_bytes())
    assert body["pid"] > 0


@pytest.mark.parametrize("method,url", [("POST", "/gc"), ("POST", "/import"), ("DELETE", "/delete/missing")])
def test_free_pro_only_endpoints(client, method, url):
    result = client.request(method, url)
    assert result.status_code == 403 and result.json() == {"detail": "Pro feature"}


@pytest.mark.parametrize("text", ["", "    ", "\r\n", "\t"])
def test_empty_buffer(client, text):
    assert client.post("/buffer", json={"content": text}).json() == {"status": "skipped", "count": 0, "reason": "empty"}
    assert client.get("/list").json()["total"] == 0


def test_api_saves_fts_and_vector_and_preserves_labels(client):
    body = {"content": "quartz basalt", "agent_name": "", "local_id": "external-local",
            "session_id": "conversation", "turn_id": "a"}
    assert client.post("/buffer", json=body).json() == {"status": "ok", "count": 1}
    assert client.post("/buffer", json=body).json()["reason"] == "exact_duplicate"
    row, = client.get("/list").json()["records"]
    assert {key: row[key] for key in body} == body
    match, = client.post("/search", json={"query": "quartz basalt", "session_id": "conversation"}).json()["results"]
    assert match["id"] == row["id"] and match["score"] == pytest.approx(1, abs=1e-6)


def test_manual_api_buffer_purifies_fenced_code(client):
    text = "header\n```\ninternal example\n```\nfooter"
    assert client.post("/buffer", json={"content": text}).json()["count"] == 1
    row, = client.get("/list").json()["records"]
    assert row["content"] == "header\n[code omitted]\nfooter"


@pytest.mark.parametrize("query", ["", " ", "missing"])
def test_empty_search(client, query):
    assert client.post("/search", json={"query": query}).json()["results"] == []


@pytest.mark.parametrize("body", [{"since": "yesterday"}, {"until": "2026-13-01"},
                                 {"since": "2026-02-01", "until": "2026-01-01"}])
def test_invalid_time_bounds(client, body):
    result = client.post("/search", json={"query": "text", **body})
    assert result.status_code == 400


def test_repair_shares_budget_and_continues_after_migration(client, config):
    for text in ("jasper", "marble", "agate"):
        assert n3memory.save_record(text, config)["status"] == "ok"
    with n3memory.open_db() as conn:
        for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1")):
            database.set_meta(conn, key, value)
    assert client.post("/repair", json={"max_records": 1}).json() == {"status": "ok", "count": 1}
    assert client.post("/repair").json() == {"status": "ok", "count": 2}
    assert client.post("/repair").json() == {"status": "ok", "count": 0}


def test_failed_repair_embedding_counts_no_change(client, config, monkeypatch):
    n3memory.save_record("disk-first content", config)
    def no_embedding(*args):
        raise RuntimeError("uncached")
    monkeypatch.setattr(processor, "embed_passage", no_embedding)
    assert client.post("/repair").json() == {"status": "ok", "count": 0}
    assert client.get("/list").json()["total"] == 1


@pytest.fixture
def real_client(config):
    with TestClient(n3memory.app, base_url=f'http://127.0.0.1:{config["server_port"]}') as test:
        yield test


class TestHealth:
    def test_health_ok(self, real_client):
        r = real_client.get("/health").json()
        assert r["status"] == "ok" and r["root"] == str(paths.HOME_DIR) and len(r["code_version"]) == 16 and r["pid"]


class TestBuffer:
    def test_save_content(self, real_client):
        assert real_client.post("/buffer", json={"content": "[user] hello"}).json() == {"status": "ok", "count": 1}

    def test_empty_content_skipped(self, real_client):
        r = real_client.post("/buffer", json={"content": "   "}).json()
        assert r["status"] == "skipped" and r["reason"] == "empty"

    def test_agent_name_saved(self, real_client):
        real_client.post("/buffer", json={"content": "x y z", "agent_name": "claude-code"})
        assert real_client.get("/list").json()["records"][0]["agent_name"] == "claude-code"

    def test_exact_dedup(self, real_client):
        real_client.post("/buffer", json={"content": "dup", "turn_id": "t"})
        r = real_client.post("/buffer", json={"content": "dup", "turn_id": "t"}).json()
        assert r["status"] == "skipped" and r["reason"] == "exact_duplicate"

    def test_code_block_purified(self, real_client):
        real_client.post("/buffer", json={"content": "a\n```\ncode\n```\nb"})
        assert real_client.get("/list").json()["records"][0]["content"] == "a\n[code omitted]\nb"


class TestSearch:
    def test_empty_db_search(self, real_client):
        r = real_client.post("/search", json={"query": "anything"}).json()
        assert r["results"] == []

    def test_save_then_search(self, real_client):
        real_client.post("/buffer", json={"content": "[user] 坂本龍馬は土佐藩の出身です", "turn_id": "t1"})
        r = real_client.post("/search", json={"query": "坂本龍馬は土佐藩の出身です"}).json()
        assert r["results"] and "坂本龍馬" in r["results"][0]["content"]

    def test_empty_query(self, real_client):
        assert real_client.post("/search", json={"query": ""}).json()["results"] == []

    def test_score_returned(self, real_client):
        real_client.post("/buffer", json={"content": "[user] sample sentence about foxes"})
        row = real_client.post("/search", json={"query": "sample sentence about foxes"}).json()["results"][0]
        assert row["score"] > 0 and {"filter_score", "cos_sim", "keyword_relevance", "weak", "agent_name"} <= set(row)


class TestRepair:
    def test_repair_runs(self, real_client):
        assert real_client.post("/repair").json() == {"status": "ok", "count": 0}

    def test_count_excludes_unrepaired_records(self, real_client, config, monkeypatch):
        assert n3memory.save_record("[user] direct record without vector", config)["status"] == "ok"

        def unavailable(*args):
            raise RuntimeError("no model")

        monkeypatch.setattr(processor, "embed_passage", unavailable)
        assert real_client.post("/repair", json={}).json()["count"] == 0


class TestList:
    def test_list_returns_records(self, real_client):
        assert real_client.get("/list").json() == {"records": [], "total": 0}

    def test_list_after_save(self, real_client):
        real_client.post("/buffer", json={"content": "one"})
        assert real_client.get("/list").json()["total"] == 1


class TestDelete:
    def test_delete_returns_403(self, real_client):
        assert real_client.delete("/delete/abc").status_code == 403

    def test_delete_nonexistent_also_403(self, real_client):
        assert real_client.delete("/delete/does-not-exist").status_code == 403

    def test_delete_detail_is_pro(self, real_client):
        assert real_client.delete("/delete/abc").json()["detail"] == "Pro feature"


class TestGC:
    def test_gc_returns_403(self, real_client):
        assert real_client.post("/gc").status_code == 403

    def test_gc_detail_is_pro(self, real_client):
        assert "Pro" in real_client.post("/gc").json()["detail"]


class TestImport:
    def test_import_returns_403(self, real_client):
        assert real_client.post("/import").status_code == 403

    def test_import_with_data_returns_403(self, real_client):
        assert real_client.post("/import", json={"records": [{"content": "x"}]}).status_code == 403

    def test_import_detail_is_pro(self, real_client):
        assert "Pro" in real_client.post("/import").json()["detail"]


def test_installed_registered_hooks_save_recall_and_exclude(installed, tmp_path, isolated):
    python, _ = installed
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    (isolated / "config.json").write_text(json.dumps({"server_port": port}), encoding="utf-8")
    cli = [str(python), "-I", "-B", "-m", "n3memorycore_free_codex.n3memory"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2")
    registry = Path(env["N3MC_CODEX_HOOKS_PATH"])
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}"

    def run(command, payload=None):
        result = subprocess.run(command, cwd=tmp_path, env=env,
                                input=json.dumps(payload) if payload else None, capture_output=True,
                                text=True, encoding="utf-8", timeout=125)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def ask(event, session, turn, body):
        field = "prompt" if event == "UserPromptSubmit" else "last_assistant_message"
        payload = {"hook_event_name": event, "session_id": session, "turn_id": turn, field: body}
        command = handlers[event]
        return json.loads(run(command if os.name == "nt" else shlex.split(command), payload) or "{}")

    assert "Registered" in run([*cli, "--init"])
    document = json.loads(registry.read_bytes())["hooks"]
    handlers = {event: groups[0]["hooks"][0]["command"] for event, groups in document.items()}
    prompt, stop = "UserPromptSubmit", "Stop"
    assert set(handlers) == {prompt, stop}
    try:
        for index, (question, reply) in enumerate((
            ("In which building is the survey desk?", "The survey desk is in Juniper Hall."),
            ("What time do the practice sessions begin?", "Practice sessions begin before noon."),
            ("Which instrument did the choir purchase?", "The choir purchased a portable keyboard."),
        ), 1):
            turn = f"separate-{index}"
            context = ask(prompt, "first", turn, question)
            assert "hookSpecificOutput" in context
            assert ask(stop, "first", turn, reply) == {}
            whole = run([*cli, "--show-turn", turn])
            assert question in whole and reply in whole
        response = ask(prompt, "second", "recall", "Where is the survey desk located?")
        assert "Juniper Hall" in response["hookSpecificOutput"]["additionalContext"]
        assert ask(stop, "second", "recall", "Juniper Hall is the building.") == {}
        assert "systemMessage" in ask(prompt, "second", "excluded", "Please don't save this message.\nHidden phrase.")
        assert "systemMessage" in ask(stop, "second", "excluded", "Hidden response.")
        assert "Hidden" not in run([*cli, "--list", "--format", "jsonl"])
        assert "Hidden" not in (isolated / ".memory" / "audit.log").read_text(encoding="utf-8")
        connection = sqlite3.connect(isolated / ".memory" / "n3memory.db")
        try:
            connection.enable_load_extension(True)
            sqlite_vec.load(connection)
            assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 8
        finally:
            connection.close()

        with opener.open(url + "/health", timeout=2) as result:
            identity = json.load(result)
        assert Path(identity["root"]) == isolated
        memory = isolated / ".memory"
        port_record = memory / "n3mc.port.json"
        assert json.loads(port_record.read_bytes()) == {"pid": identity["pid"], "port": port}
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            replacement = reservation.getsockname()[1]
        settings = isolated / "config.json"
        config = dict(json.loads(settings.read_bytes()), server_port=replacement)
        settings.write_text(json.dumps(config), encoding="utf-8")

        assert "Re-embedded 8 record(s)" in run([*cli, "--reembed"])
        with pytest.raises(OSError):
            opener.open(url + "/health", timeout=2)
        assert not (memory / "n3mc.pid").exists() and not port_record.exists()
    finally:
        try:
            with opener.open(url + "/health", timeout=2) as result:
                identity = json.load(result)
        except OSError:
            identity = None
        if identity is not None:
            assert Path(identity["root"]) == isolated
            payload = json.dumps({"root": str(isolated)}).encode("utf-8")
            with opener.open(Request(url + "/shutdown", payload, {"Content-Type": "application/json"}), timeout=5) as result:
                assert json.load(result)["status"] == "ok"
            end = time.monotonic() + 15
            while time.monotonic() < end:
                try:
                    with opener.open(url + "/health", timeout=1):
                        pass
                except OSError:
                    break
                time.sleep(0.25)
            else:
                pytest.fail("The isolated memory server did not stop")
