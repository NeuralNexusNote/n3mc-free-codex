"""Ranking math, chunk limits, result shaping and offline model behavior."""

from datetime import datetime, timedelta, timezone
import math

import pytest

from n3memorycore_free_codex import store
from n3memorycore_free_codex.core import database, processor


@pytest.mark.parametrize("distance,cos", [(0, 1), (1, 0.5), (math.sqrt(2), 0), (2, 0)])
def test_cosine_conversion(distance, cos):
    assert processor.cosine_sim_from_l2(distance) == pytest.approx(cos)


@pytest.mark.parametrize("days,decay", [(0, 1), (90, 0.5), (180, 0.25), (360, 0.0625)])
def test_time_decay(days, decay):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    saved = now - timedelta(days=days)
    assert processor.compute_time_decay(saved.isoformat(), 90, now) == decay


@pytest.mark.parametrize("score,maximum,tiny,relevance", [
    (-0.09, 10, False, 0), (-0.1, 0.1, False, 0.1), (-5, 20, False, 0.25),
    (-1e-6, 1e-6, True, 1), (0, 0, True, 0), (-2, 2, False, 1),
])
def test_keyword_normalization(score, maximum, tiny, relevance):
    assert processor.keyword_relevance(score, maximum, 0.1, tiny) == pytest.approx(relevance)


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


@pytest.mark.parametrize("width", [1, 2, 7, 40, 400])
def test_chunk_width_and_content(width):
    text = "x" * 10 + "\r\n\r\n" + "y" * 400
    chunks = processor.chunk_text(text, max_chars=width)
    assert all(0 < len(chunk) <= width and chunk.strip() for chunk in chunks)
    assert sum(chunk.count("x") for chunk in chunks) >= 10
    assert sum(chunk.count("y") for chunk in chunks) >= 400


def test_chunks_prefer_japanese_boundary_and_number_nonblank_only():
    chunks = processor.chunk_text("これは前半です。これは後半です。", max_chars=11, overlap=0)
    assert chunks == ["これは前半です。", "これは後半です。"]
    assert processor.add_chunk_prefixes([chunks[0], " \t", chunks[1]], "user") == [
        "[user 1/2] これは前半です。", "[user 2/2] これは後半です。"]


@pytest.mark.parametrize("stored,current,expected", [("a", "a", 1), ("b", "a", 0.6), (None, None, 0.6)])
def test_session_bias(stored, current, expected):
    assert processor.b_session(stored, current) == expected


def test_vector_failure_keeps_fts_and_reports_source(config, connection, vectors, monkeypatch):
    store.save_record("garden marker", config, turn_id="a")
    def unavailable(*args):
        raise RuntimeError("model unavailable")
    monkeypatch.setattr(processor, "embed_query", unavailable)
    data = processor.hybrid_search(connection, "garden", config)
    assert data["search_failed_sources"] == ["vector"]
    assert data["results"][0]["content"] == "garden marker"
    assert "partial memory search" in processor.render_memory_context("garden", data)


@pytest.mark.parametrize("bigram", [False, True])
def test_each_keyword_failure_keeps_other_source(config, connection, vectors, monkeypatch, bigram):
    store.save_record("garden marker", config, turn_id="a", embed=True)
    original = database.search_fts
    def unreliable(*args, **kwargs):
        if kwargs.get("bigram") is bigram:
            raise RuntimeError("one index unavailable")
        return original(*args, **kwargs)
    monkeypatch.setattr(database, "search_fts", unreliable)
    response = processor.hybrid_search(connection, "garden marker", config)
    assert response["search_failed_sources"] == ["bigram" if bigram else "trigram"]
    assert response["results"]


def test_model_failure_retries_once_per_model(monkeypatch):
    monkeypatch.setattr(processor, "_models", {})
    monkeypatch.setattr(processor, "_failed", {})
    attempts = []
    def load(name):
        attempts.append(name)
        if name == "missing":
            raise OSError("uncached")
        return name
    monkeypatch.setattr(processor, "_load_model", load)
    for attempt in range(2):
        with pytest.raises((OSError, RuntimeError)):
            processor.get_model("missing")
    assert processor.get_model("other") == "other"
    assert attempts == ["missing", "other"]


@pytest.fixture(scope="module")
def real_model():
    import torch
    from sentence_transformers import SentenceTransformer
    torch.set_num_threads(2)
    return SentenceTransformer(processor.MODEL_NAME, device="cpu", local_files_only=True)


def test_real_embedding_dimension_normalization_and_semantic_similarity(real_model, monkeypatch):
    monkeypatch.setattr(processor, "get_model", lambda name: real_model)
    passage = processor.embed_passage("The annual meeting is in the north annex.")
    same = processor.embed_query("Where is the annual meeting? At the north annex.")
    other = processor.embed_query("How do dolphins navigate the ocean?")
    assert len(passage) == len(same) == len(other) == 768
    for vector in (passage, same, other):
        assert math.sqrt(sum(value ** 2 for value in vector)) == pytest.approx(1.0, abs=1e-5)
    assert processor._cosine(passage, same) > processor._cosine(passage, other)
