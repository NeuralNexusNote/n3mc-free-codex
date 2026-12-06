"""Layer 3: the FastAPI endpoints through TestClient. The client fixture loads the real model."""
import json

import pytest
from fastapi.testclient import TestClient

from n3memorycore_free_codex import n3memory
from n3memorycore_free_codex.core import processor
from n3memorycore_free_codex.core.database import get_connection, init_db, insert_memory
from tests.conftest import TEST_PORT, FakeModel, basis, use_model


@pytest.fixture
def client(monkeypatch, real_model, isolate):
    use_model(monkeypatch, real_model)
    with TestClient(n3memory.app, base_url=f"http://127.0.0.1:{TEST_PORT}") as c:
        yield c


def _buffer(client, content, **kw):
    return client.post("/buffer", json={"content": content, **kw}).json()


class TestHealth:
    def test_health_ok(self, client, isolate):
        h = client.get("/health").json()
        assert h["status"] == "ok"
        assert n3memory._same_path(h["root"], str(isolate["data"]))
        assert len(h["code_version"]) == 16
        assert isinstance(h["pid"], int)


class TestBuffer:
    def test_save_content(self, client):
        assert _buffer(client, "坂本龍馬は土佐藩出身の志士である。") == {"status": "ok", "count": 1}

    def test_empty_content_skipped(self, client):
        assert _buffer(client, "   ") == {"status": "skipped", "count": 0, "reason": "empty"}

    def test_agent_name_saved(self, client):
        _buffer(client, "named record", agent_name="claude-code")
        recs = client.get("/list").json()["records"]
        assert recs[0]["agent_name"] == "claude-code"

    def test_exact_dedup(self, client):
        assert _buffer(client, "same text")["status"] == "ok"
        assert _buffer(client, "same text") == {"status": "skipped", "count": 0, "reason": "exact_duplicate"}

    def test_code_block_purified(self, client):
        _buffer(client, "here:\n```python\nprint('x')\n```\ndone")
        recs = client.get("/list").json()["records"]
        assert recs[0]["content"] == "here:\n[code omitted]\ndone"


class TestSearch:
    def test_empty_db_search(self, client):
        r = client.post("/search", json={"query": "anything"}).json()
        assert r["results"] == [] and r["pairs"] == {}

    def test_save_then_search(self, client):
        _buffer(client, "坂本龍馬は薩長同盟の成立に関わった。")
        _buffer(client, "今日の昼食はカレーライスだった。")
        r = client.post("/search", json={"query": "坂本龍馬"}).json()
        assert "坂本龍馬" in r["results"][0]["content"]

    def test_empty_query(self, client):
        _buffer(client, "something")
        r = client.post("/search", json={"query": ""}).json()
        assert r["results"] == []

    def test_score_returned(self, client):
        _buffer(client, "The Eiffel Tower is in Paris.")
        r = client.post("/search", json={"query": "Eiffel Tower"}).json()
        row = r["results"][0]
        for key in ("id", "content", "score", "timestamp", "turn_id", "weak", "agent_name", "session_id",
                    "filter_score", "cos_sim", "keyword_relevance"):
            assert key in row
        assert 0 < row["score"] <= 1


@pytest.mark.parametrize(("query", "content", "weak"), [
    ("閲覧室の開館時刻は？", "閲覧室の改修について打ち合わせをした。", True),
    ("Who designed the annex?", "Mira photographed the annex.", False),
])
def test_search_ignores_obsolete_cross_encoder_config(monkeypatch, isolate, query, content, weak):
    config_file = isolate["data"] / "config.json"
    legacy = {
        "server_port": TEST_PORT,
        "rerank_enabled": True,
        "rerank_model": "unused-reranker",
        "evidence_gate_enabled": True,
        "evidence_min_rerank": 1.0,
    }
    config_file.write_text(json.dumps(legacy), encoding="utf-8")
    use_model(monkeypatch, FakeModel({query: basis(0), content: basis(0)}))
    with TestClient(n3memory.app, base_url=f"http://127.0.0.1:{TEST_PORT}") as client:
        assert _buffer(client, content, turn_id="saved-turn")["status"] == "ok"
        response = client.post("/search", json={"query": query})

    assert response.status_code == 200
    result = response.json()
    assert result["results"][0]["content"] == content
    assert result["results"][0]["weak"] is weak
    assert "no_evidence" not in result
    assert all(json.loads(config_file.read_text(encoding="utf-8"))[key] == value
               for key, value in legacy.items())


class TestRepair:
    def test_repair_runs(self, client):
        c = get_connection(n3memory.DB_PATH)
        init_db(c)
        insert_memory(c, "x1", "a record saved without a vector", "2026-01-01T00:00:00+00:00", "o")
        c.close()
        assert client.post("/repair").json()["count"] >= 1
        assert client.post("/repair").json()["count"] == 0

    def test_count_excludes_unrepaired_records(self, client, monkeypatch):
        client.post("/repair")
        c = get_connection(n3memory.DB_PATH)
        insert_memory(c, "x2", "no vector and no model", "2026-01-01T00:00:00+00:00", "o")
        c.close()

        def broken(*a, **k):
            raise RuntimeError("model unavailable")
        monkeypatch.setattr(processor, "get_model", broken)
        assert client.post("/repair").json()["count"] == 0


class TestList:
    def test_list_returns_records(self, client):
        r = client.get("/list").json()
        assert r == {"records": [], "total": 0}

    def test_list_after_save(self, client):
        _buffer(client, "first")
        _buffer(client, "second")
        r = client.get("/list").json()
        assert r["total"] == 2
        assert [x["content"] for x in r["records"]] == ["first", "second"]


class TestDelete:
    def test_delete_returns_403(self, client):
        _buffer(client, "keep me")
        rid = client.get("/list").json()["records"][0]["id"]
        assert client.delete(f"/delete/{rid}").status_code == 403
        assert client.get("/list").json()["total"] == 1

    def test_delete_nonexistent_also_403(self, client):
        assert client.delete("/delete/nope").status_code == 403

    def test_delete_detail_is_pro(self, client):
        assert client.delete("/delete/nope").json() == {"detail": "Pro feature"}


class TestGC:
    def test_gc_returns_403(self, client):
        assert client.post("/gc").status_code == 403

    def test_gc_detail_is_pro(self, client):
        assert client.post("/gc").json() == {"detail": "Pro feature"}


class TestImport:
    def test_import_returns_403(self, client):
        assert client.post("/import").status_code == 403

    def test_import_with_data_returns_403(self, client):
        assert client.post("/import", json={"records": [{"content": "x"}]}).status_code == 403

    def test_import_detail_is_pro(self, client):
        assert client.post("/import").json() == {"detail": "Pro feature"}


def test_value_check_only_uses_visible_evidence_from_the_same_turn():
    def hit(turn, content, weak=False):
        return {"id": content, "turn_id": turn, "content": content, "weak": weak}

    rows = [hit("wrong", "[user] Is the fee $35?"), hit("right", "[user] Tell me the fee."),
            hit(None, "Changed the fee schedule."), hit(None, "The fee is $40."),
            hit("weak", "The fee is $20.", weak=True)]
    pairs = {"wrong": [rows[0], {"content": "Please check with reception."}],
             "right": [rows[1], {"content": "It costs $45."}]}
    ranked, kept, omitted = processor._check_visible_values(
        "What is the fee?", rows, pairs, {"wrong": 2, "right": 1})
    assert [r["id"] for r in ranked] == [rows[i]["id"] for i in (1, 3, 0, 2, 4)]
    assert [r["weak"] for r in ranked] == [False, False, True, True, True]
    assert list(kept) == ["right"] and omitted == {"right": 1}
    assert rows[0]["weak"] is False


@pytest.mark.parametrize(("query", "content", "weak"), [
    ("窓口の電話番号は？", "窓口は3階です。", True),
    ("窓口の電話番号は？", "窓口は 03-1234-5678 です。", False),
    ("受付のメールアドレスは？", "窓口は desk@example.org です。", False),
    ("会場の参加費はいくら？", "参加費は無料です。", False),
    ("What time does the office open?", "The office opens at noon.", False),
    ("資料館の開館時刻は？", "見学には2時間かかります。", True),
    ("係員は何人いますか？", "受付に3人います。", False),
    ("電話番号の変更手順を教えて", "窓口で申請する。", False),
])
def test_value_check_keeps_related_rows_but_distinguishes_evidence(query, content, weak):
    row = {"id": "m", "turn_id": None, "content": content, "weak": False}
    ranked, _, _ = processor._check_visible_values(query, [row], {}, {})
    assert ranked[0]["weak"] is weak


@pytest.mark.parametrize(("query", "unrelated", "answer"), [
    ("山猫書店の店長の氏名は？", "山猫書店の定休日は月曜日。別の店の店長は高橋葵です。",
     "山猫書店の店長は佐々木凛です。"),
    ("未登録の虹色旅館のチェックイン時刻は？", "業務データは午前2時にバックアップします。",
     "虹色旅館のチェックインは15:00です。"),
    ("虹色旅館のチェックイン時刻は？",
     "虹色旅館の清掃は午前2時です。虹色旅館の清掃は午前2時、チェックインには身分証明書が必要です。",
     "虹色旅館のチェックインは15:00です。"),
    ("業務データのバックアップ時刻は？", "業務データは午前2時まで閲覧できます。",
     "業務データは毎晩午前2時にバックアップします。"),
    ("Which carrier handles our international sample shipments?",
     "Project Maple samples must be stored at minus twenty degrees Celsius.",
     "海外向けのサンプル発送にはDHLを利用します。"),
    ("Which courier handles our international sample shipments?",
     "We ship domestic samples via Local Parcel. Do we ship international samples via Local Parcel?",
     "We ship international samples using Polar Freight."),
])
def test_requested_fact_requires_subject_and_attribute_in_visible_statement(query, unrelated, answer):
    rows = [
        {"id": key, "turn_id": key, "content": "[claude] " + text, "weak": False}
        for key, text in [("unrelated", unrelated), ("answer", answer)]
    ]
    ranked, _, _ = processor._check_visible_values(query, rows, {}, {})
    assert [(row["id"], row["weak"]) for row in ranked] == [("answer", False), ("unrelated", True)]


@pytest.mark.parametrize(("query", "answer"), [
    ("What is the cost of switching to WAL mode?", "The cost is mostly write latency in WAL mode."),
    ("このプロジェクトのリポジトリの名前は？", "このプロジェクトのリポジトリ名は n3mc-free-codex です。"),
    ("How many members does this struct have?", "The members are declared in the generated struct."),
    ("What time does the nightly build start failing?", "The nightly build starts failing after packaging."),
    ("What's the price we pay in latency for synchronous=FULL?", "The price in latency is higher under load."),
    ("What is the budget for this project?", "The budget is subject to board approval."),
    ("使用例もお願いします。\n窓口の電話番号は？", "窓口は3階です。"),
    ("補足" * 80 + "。窓口の電話番号は？", "窓口は3階です。"),
])
def test_topic_statement_stays_strong_and_keeps_its_exchange(conn, query, answer):
    from tests.conftest import add, basis

    add(conn, f"[claude] {answer}", vec=basis(0), turn_id="topic")
    result = processor.hybrid_search(conn, query, query_vec=basis(0))
    assert [(r["turn_id"], r["weak"]) for r in result["results"]] == [("topic", False)]
    assert list(result["pairs"]) == ["topic"]
