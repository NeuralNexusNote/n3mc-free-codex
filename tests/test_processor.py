"""Ranking math, chunk limits, result shaping and offline model behavior."""

from datetime import datetime, timedelta, timezone
import math

import pytest

from n3memorycore_free_codex import n3memory
from n3memorycore_free_codex.core import database, processor


@pytest.mark.parametrize("text,expected", [
    ("before\n```python\nprint(2)\n```\nafter", "before\n[code omitted]\nafter"),
    ("open with ``` in prose", "open with ``` in prose"),
    ("text `x` plus more", "text `x` plus more"),
    ("~~~~text\nend\n~~~\nsecret\n~~~~\nvisible", "[code omitted]\nvisible"),
    ("````text\n```\ninside\n````\nfinished", "[code omitted]\nfinished"),
    ("head\n```\na\n```\nmiddle\n```\nb\n```\ntail",
     "head\n[code omitted]\nmiddle\n[code omitted]\ntail"),
    ("no code\r\n\tkeep spacing", "no code\r\n\tkeep spacing"),
])
def test_fence_processing(text, expected):
    assert processor.purify_text(text) == expected


def test_vector_failure_keeps_fts_and_reports_source(config, connection, vectors, monkeypatch):
    n3memory.save_record("garden marker", config, turn_id="a")
    def unavailable(*args):
        raise RuntimeError("model unavailable")
    monkeypatch.setattr(processor, "embed_query", unavailable)
    data = processor.hybrid_search(connection, "garden", config)
    assert data["search_failed_sources"] == ["vector"]
    assert data["results"][0]["content"] == "garden marker"
    assert "partial memory search" in processor.render_memory_context("garden", data)


@pytest.mark.parametrize("bigram", [False, True])
def test_each_keyword_failure_keeps_other_source(config, connection, vectors, monkeypatch, bigram):
    n3memory.save_record("garden marker", config, turn_id="a", embed=True)
    original = database.search_fts
    def unreliable(*args, **kwargs):
        if kwargs.get("bigram") is bigram:
            raise RuntimeError("one index unavailable")
        return original(*args, **kwargs)
    monkeypatch.setattr(database, "search_fts", unreliable)
    response = processor.hybrid_search(connection, "garden marker", config)
    assert response["search_failed_sources"] == ["bigram" if bigram else "trigram"]
    assert response["results"]


@pytest.fixture
def real_model(monkeypatch):
    import torch

    torch.set_num_threads(2)
    model = processor.get_model()
    monkeypatch.setattr(processor, "get_model", lambda name=processor.MODEL_NAME: model)
    return model


class TestCosineSim:
    def test_identical_vectors(self):
        assert processor.cosine_sim_from_l2(0.0) == 1.0

    def test_orthogonal_vectors(self):
        assert abs(processor.cosine_sim_from_l2(2 ** 0.5)) < 1e-9

    def test_negative_clamped(self):
        assert processor.cosine_sim_from_l2(2.0) == 0.0

    def test_midpoint(self):
        assert abs(processor.cosine_sim_from_l2(1.0) - 0.5) < 1e-9


class TestTimeDecay:
    def test_current_time_is_one(self):
        now = datetime.now(timezone.utc)
        assert abs(processor.compute_time_decay(now.isoformat(), 90, now) - 1.0) < 1e-9

    def test_half_life(self):
        now = datetime.now(timezone.utc)
        ts = (now - timedelta(days=90)).isoformat()
        assert abs(processor.compute_time_decay(ts, 90, now) - 0.5) < 1e-6

    def test_floor_value(self):
        now = datetime.now(timezone.utc)
        ts = (now - timedelta(days=3650)).isoformat()
        assert 0 < processor.compute_time_decay(ts, 90, now) < 1e-10

    def test_bad_timestamp_returns_one(self):
        assert processor.compute_time_decay("garbage", 90) == 1.0


class TestKeywordRelevance:
    def test_below_threshold_is_zero(self):
        assert processor.keyword_relevance(-0.05, 5.0, 0.1) == 0.0

    def test_full_relevance(self):
        assert processor.keyword_relevance(-4.0, 4.0, 0.1) == 1.0

    def test_partial_relevance(self):
        assert abs(processor.keyword_relevance(-2.0, 4.0, 0.1) - 0.5) < 1e-9

    def test_zero_max(self):
        assert abs(processor.keyword_relevance(-0.5, 0.5, 0.1) - 0.5) < 1e-9
        assert processor.keyword_relevance(-0.5, 0.0, 0.1, small_db=True) == 0.0

class TestPurification:
    def test_code_block_replaced(self):
        assert processor.purify_text("a\n```python\nprint(1)\n```\nb") == "a\n[code omitted]\nb"

    def test_inline_code_preserved(self):
        assert processor.purify_text("use `x = 1` here") == "use `x = 1` here"

    def test_multiple_blocks_replaced(self):
        out = processor.purify_text("```\na\n```\nmid\n```\nb\n```")
        assert out == "[code omitted]\nmid\n[code omitted]"

    def test_no_code_block_unchanged(self):
        assert processor.purify_text("plain text") == "plain text"

    def test_backticks_in_prose_are_not_a_fence(self):
        src = "To start a block type ``` then the language\nSome explanation that matters.\n```python\nprint(1)\n```\nAfter."
        assert processor.purify_text(src) == ("To start a block type ``` then the language\nSome explanation that matters.\n"
                                      "[code omitted]\nAfter.")

    def test_backticks_inside_code_do_not_close(self):
        src = 'First:\n```python\nprint("```")\n```\nText between the blocks.\n```python\ny = 2\n```\nEnd.'
        assert processor.purify_text(src) == "First:\n[code omitted]\nText between the blocks.\n[code omitted]\nEnd."
        assert processor.purify_text("x\n````\n```\ninner\n```\n````\ny") == "x\n[code omitted]\ny"

class TestEmbedding:
    def test_passage_embedding_shape(self, real_model):
        vector = processor.embed_passage("hello")
        assert len(vector) == 768
        assert math.sqrt(sum(value ** 2 for value in vector)) == pytest.approx(1.0, abs=1e-5)

    def test_query_embedding_shape(self, real_model):
        vector = processor.embed_query("hello")
        assert len(vector) == 768
        assert math.sqrt(sum(value ** 2 for value in vector)) == pytest.approx(1.0, abs=1e-5)

    def test_same_text_similar(self, real_model):
        a, b = processor.embed_passage("東京は日本の首都です"), processor.embed_query("日本の首都は東京")
        assert sum(x * y for x, y in zip(a, b)) > 0.85


class TestRefresh:
    def test_exact_duplicate_not_inserted(self, config):
        assert n3memory.save_record("same", config)["status"] == "ok"
        assert n3memory.save_record("same", config)["reason"] == "exact_duplicate"

    def test_below_threshold_not_duplicate(self, config):
        assert n3memory.save_record("same.", config)["status"] == "ok"
        assert n3memory.save_record("same!", config)["status"] == "ok"


class TestBiasScoring:
    def test_session_match(self):
        assert processor.b_session("s", "s") == 1.0

    def test_session_mismatch_lower(self):
        assert processor.b_session("a", "b") == 0.6 and processor.b_session(None, "b") == 0.6 and processor.b_session("a", None) == 0.6

    def test_full_score_formula(self, config, connection, vectors, monkeypatch):
        n3memory.save_record("sample query", config, embed=True, session_id="other")
        monkeypatch.setattr(processor, "compute_time_decay", lambda *args: 0.5)
        result = processor.hybrid_search(connection, "sample query", config, "current")["results"][0]
        filtering_score = 0.7 * result["cos_sim"] + 0.3 * result["keyword_relevance"]
        assert result["filter_score"] == pytest.approx(filtering_score)
        assert result["score"] == pytest.approx(filtering_score * 0.5 * 0.6)
