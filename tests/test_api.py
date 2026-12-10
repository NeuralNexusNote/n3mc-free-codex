"""Exercise the HTTP contracts using a disposable database."""

import inspect

import pytest

from n3memorycore_free_codex import n3memory, paths, state, store
from n3memorycore_free_codex.core import database, processor


def test_health_has_data_root_code_hash_and_pid(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["root"] == str(paths.HOME_DIR)
    assert body["code_version"] == state.compute_code_version(paths.CONFIG_FILE.read_bytes())
    assert body["pid"] > 0


@pytest.mark.parametrize("method,url,body", [
    ("GET", "/health", None), ("GET", "/list", None),
    ("POST", "/buffer", {"content": "text"}), ("POST", "/search", {"query": "keyword"}),
    ("POST", "/repair", {}), ("POST", "/shutdown", {"root": "other"}),
    ("POST", "/gc", {}), ("POST", "/import", {}), ("DELETE", "/delete/id", None),
])
@pytest.mark.parametrize("headers", [{"Host": "other.example:18526"}, {"Origin": "null"}, {"Origin": "http://invalid"}])
def test_every_route_rejects_foreign_host_or_origin(client, method, url, body, headers):
    assert client.request(method, url, headers=headers, json=body).status_code == 403


def test_localhost_header_is_accepted(client):
    assert client.get("/health", headers={"Host": "localhost:18526"}).status_code == 200


@pytest.mark.parametrize("handler", [n3memory.api_buffer, n3memory.api_search, n3memory.api_list, n3memory.api_repair])
def test_database_handlers_run_outside_event_loop(handler):
    assert not inspect.iscoroutinefunction(handler)


@pytest.mark.parametrize("method,url", [("POST", "/gc"), ("POST", "/import"), ("DELETE", "/delete/missing")])
def test_free_pro_only_endpoints(client, method, url):
    result = client.request(method, url)
    assert result.status_code == 403 and result.json() == {"detail": "Pro feature"}


def test_shutdown_checks_exact_data_root(client):
    assert client.post("/shutdown", json={"root": str(paths.HOME_DIR.parent)}).status_code == 403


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
        assert store.save_record(text, config)["status"] == "ok"
    with store.open_db() as conn:
        for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1")):
            database.set_meta(conn, key, value)
    assert client.post("/repair", json={"max_records": 1}).json() == {"status": "ok", "count": 1}
    assert client.post("/repair").json() == {"status": "ok", "count": 2}
    assert client.post("/repair").json() == {"status": "ok", "count": 0}


def test_failed_repair_embedding_counts_no_change(client, config, monkeypatch):
    store.save_record("disk-first content", config)
    def no_embedding(*args):
        raise RuntimeError("uncached")
    monkeypatch.setattr(processor, "embed_passage", no_embedding)
    assert client.post("/repair").json() == {"status": "ok", "count": 0}
    assert client.get("/list").json()["total"] == 1
