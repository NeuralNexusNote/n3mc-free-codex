"""Ranking and context assembly without loading the embedding model."""

import pytest

from n3memorycore_free_codex import store
from n3memorycore_free_codex.core import database, processor


def test_later_reply_cannot_change_historical_search(config, connection, vectors):
    for turn, text in (("a", "[user] quartz"), ("b", "[user] quartz specimen")):
        store.save_record(text, config, embed=True, turn_id=turn)
    connection.execute("UPDATE memories SET timestamp='2026-12-01T00:00:00+00:00'")
    for turn in ("a", "b"):
        store.save_record("[claude] quartz specimen", config, embed=True, turn_id="later-" + turn)
    connection.execute("UPDATE memories SET timestamp='2026-12-03T00:00:00+00:00' WHERE content LIKE '[claude%'")
    cfg = dict(config, vector_min_cos=0.1, reply_sim_rerank_enabled=True, reply_sim_floor=0.0,
               version_order_enabled=True, version_min_chars=1)
    def search():
        return processor.hybrid_search(connection, "quartz specimen", cfg,
                                       until="2026-12-02T00:00:00+00:00")
    before = search()
    assert {row["turn_id"] for row in before["results"]} == {"a", "b"}
    connection.execute("UPDATE memories SET turn_id=substr(turn_id, 7) WHERE turn_id LIKE 'later-%'")
    after = search()
    assert [r["id"] for r in after["results"]] == [r["id"] for r in before["results"]]
    assert [r["score"] for r in after["results"]] == pytest.approx([r["score"] for r in before["results"]])
    assert all(not r.get("_version_group") for r in after["results"])


def test_pairs_are_supplementary_with_cap_and_deduplication(config, connection, vectors):
    for text in ("[user] quartz specimen", "[claude 1/2] quartz specimen", "[claude 2/2] quartz specimen"):
        store.save_record(text, config, embed=True, turn_id="quartz", session_id="s")
    result = processor.hybrid_search(connection, "quartz specimen", dict(config, vector_min_cos=0.6),
                                     "s", query_vec=vectors("quartz specimen"))
    assert len(result["results"]) == 2
    assert len(result["pairs"]["quartz"]) == 3
    output = processor.render_memory_context("quartz specimen", result)
    assert "shown above as [1]" in output
    assert output.index("## Top matches") < output.index("## Previous matching")


def test_omission_reference_connected_and_standalone(config, connection, vectors):
    store.save_record("[user] orchid marker", config, embed=True, turn_id="orchid")
    result = processor.hybrid_search(connection, "orchid marker", dict(config, pair_max_chars=1))
    assert result["pairs"] == {} and result["pairs_omitted"] == {"orchid": 1}
    assert "--show-turn orchid" in processor.render_memory_context("orchid", result)
    assert "connected product CLI" in processor.render_memory_context("orchid", result, connected=True)


def test_identical_hits_preserve_rank_and_move_all_provenance_fields():
    old = {"id": "a", "timestamp": "2000", "content": "same", "score": 0.9, "filter_score": 0.7, "session_id": "old"}
    new = dict(old, id="z", timestamp="2026", score=0.3, filter_score=0.5, session_id="new")
    assert processor._collapse([old, new]) == [dict(new, score=0.9, filter_score=0.7)]


@pytest.mark.parametrize("query,evidence,distractor", [
    ("北浜書店の店長の名前は？", "北浜書店の店長は真壁さんです。", "北浜書店の定休日は月曜日です。"),
    ("青空フェアの開会は何時？", "青空フェアの開会は9時です。", "青空フェアの到着は9時です。"),
    ("What time does the Arbor reception start?", "The Arbor reception starts at 09:30.",
     "The Arbor reception is confirmed. Hotel check-in is at 09:30."),
    ("What time is check-in for the Arbor Hotel?", "Arbor Hotel check-in is at 14:30.",
     "Arbor Hotel opens its cafe at 14:30."),
    ("Which carrier handles international sample shipments?",
     "International samples are shipped via Juniper Freight.", "International samples are stored in a freezer."),
    ("Which carrier handles international sample shipments?",
     "海外向けサンプルの配送業者は緑光物流です。", "国内向けサンプルの配送業者は白波運輸です。"),
    ("Please tell me the event fee", "The event fee is $35.", "If it costs $40, we should ask."),
])
def test_direct_question_support_stays_in_its_affirmative_clause(query, evidence, distractor):
    request = processor._requested_evidence(query)
    assert request is not None
    assert processor._has_evidence(evidence, request)
    assert not processor._has_evidence(distractor, request)


def test_supported_direct_result_survives_cutoff_and_unrelated_hit_is_weak(config, connection, vectors):
    correct = "[claude] はるか書店の店長は銀田さんです。"
    wrong = "[claude] はるか書店の店長は不在です。"
    for text, turn in [(correct, "supported"), (wrong, "other")]:
        store.save_record(text, config, embed=True, turn_id=turn)
    result = processor.hybrid_search(connection, "はるか書店の店長の氏名は？",
                                     dict(config, min_score=0.95, min_results=3))
    strong = [row["content"] for row in result["results"] if not row["weak"]]
    assert strong == [correct]
    assert wrong in [row["content"] for row in result["results"] if row["weak"]]
    assert "other" not in result["pairs"]


def test_weak_matches_do_not_create_exchanges(config, connection, vectors):
    store.save_record("needle in a large unrelated section", config, embed=True, turn_id="weak")
    result = processor.hybrid_search(connection, "needle", dict(config, min_score=1))
    assert result["results"][0]["weak"] is True
    assert result["pairs"] == {}
    result = processor.hybrid_search(connection, "needle", dict(config, min_score=1, min_results=0))
    assert result["results"] == []


def test_search_api_keeps_ranked_hits_and_other_pairs_when_one_lookup_fails(client, config, monkeypatch):
    for content, turn_id in (("quartz specimen", "failed"), ("quartz specimen quartz specimen", "retained")):
        assert store.save_record(content, config, embed=True, turn_id=turn_id)["status"] == "ok"
    original = database.get_memories_by_turn_id
    def load(conn, turn_id, *bounds):
        if turn_id == "failed":
            raise OSError("failed pair lookup details")
        return original(conn, turn_id, *bounds)
    monkeypatch.setattr(database, "get_memories_by_turn_id", load)
    response = client.post("/search", json={"query": "quartz specimen"})
    assert response.status_code == 200
    result = response.json()
    assert {row["turn_id"] for row in result["results"]} == {"failed", "retained"}
    assert list(result["pairs"]) == ["retained"]
    assert result["pairs_failed"] == ["failed"]
    markdown = processor.render_memory_context("quartz specimen", result)
    assert "supplementary exchanges could not be loaded" in markdown
    assert "failed pair lookup details" not in markdown


@pytest.mark.parametrize("failed,expected", [
    (["vector", "bigram"], "No matches from available search sources: trigram"),
    (["vector", "trigram", "bigram"], "memory search unavailable"),
])
def test_empty_degraded_search_describes_the_status(failed, expected):
    markdown = processor.render_memory_context("specimen", {"results": [], "search_failed_sources": failed})
    assert expected in markdown
    assert "No relevant memories found" not in markdown
