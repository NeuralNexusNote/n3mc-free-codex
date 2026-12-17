"""Answered exchanges of the same question. A later counter-question does not hide the stored answer, and a
question identical to the search whose exchanges are all counter-questions is no basis for an answer."""

import math
import random

import pytest

from n3memorycore_free_codex.core import database, processor

Q = "青空展示の整理番号は？"


def _unit(seed):
    rng = random.Random(seed)
    vector = [rng.gauss(0, 1) for _ in range(768)]
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector]


QV = _unit("query")


def _near(cos, seed):
    other = _unit(seed)
    dot = sum(a * b for a, b in zip(other, QV))
    other = [a - dot * b for a, b in zip(other, QV)]
    norm = math.sqrt(sum(value * value for value in other))
    return [cos * b + math.sqrt(1 - cos * cos) * a / norm for a, b in zip(other, QV)]


def _exchange(conn, turn, question, answer, day, chunks=None, seed="0"):
    vector = QV if question == Q else _near(0.3, "q" + seed)
    database.insert_memory(conn, "u-" + turn, "[user] " + question, f"2026-12-1{day}T10:00:00+00:00", "owner",
                           session_id="s-" + turn, embedding=vector, turn_id=turn)
    for index, content in enumerate(chunks or ([] if answer is None else ["[claude] " + answer])):
        database.insert_memory(conn, f"r{index}-{turn}", content, f"2026-12-1{day}T10:00:0{index + 1}+00:00",
                               "owner", session_id="s-" + turn, embedding=_near(0.5, f"r{seed}{index}"), turn_id=turn)


def _search(conn, config, query=Q):
    loose = dict(config, vector_min_cos=0.0, min_score=0.0, relative_min_score_ratio=0.0)
    return processor.hybrid_search(conn, query, loose, query_vec=QV if query == Q else _near(0.8, "other"))


def _normal(result):
    return [row for row in result["results"] if not row.get("weak")]


def _turns(result):
    return list(dict.fromkeys(row["turn_id"] for row in _normal(result) if row.get("turn_id")))


@pytest.mark.parametrize("reply,tier", [
    ("45", 1), ("Friday", 1), ("120名です。ほかに確認しますか？", 2), ("120名です\nほかに確認しますか？", 2),
    ("1. 本館ですか？", 2), ("確認します。どのホールですか？", 2), ("どこの\nホールですか？", 2),
    ("どの件ですか？", 3), ("本館ですか？\n別館ですか？", 3), ("1.5倍ですか？", 3), ("", 3), (None, 3),
    ("本館ですか？」", 3), ("本当ですか?!", 3), ("「どこ？」と聞かれました。", 1), ("Which one do you mean?", 3),
])
def test_reply_tier(reply, tier):
    assert processor.reply_tier(reply) == tier


def test_counter_question_does_not_hide_the_stored_answer(connection, config):
    _exchange(connection, "g", Q, "45", 1)
    _exchange(connection, "f", Q, "どの件ですか？", 6, seed="1")
    result = _search(connection, config)
    rows = [row for row in _normal(result) if row["content"] == "[user] " + Q]
    assert rows and rows[0]["turn_id"] == "g"
    assert "f" not in _turns(result) and "f" not in result["pairs"]
    assert "[claude] 45" in [row["content"] for row in result["pairs"]["g"]]


def test_newer_answer_wins_over_older_answer(connection, config):
    _exchange(connection, "g", Q, "45", 1)
    _exchange(connection, "h", Q, "46", 2, seed="1")
    _exchange(connection, "f", Q, "どの件ですか？", 3, seed="2")
    result = _search(connection, config)
    assert [row for row in _normal(result) if row["content"] == "[user] " + Q][0]["turn_id"] == "h"


def test_only_counter_questions_are_no_basis(connection, config):
    _exchange(connection, "f", Q, "どの件ですか？", 1)
    _exchange(connection, "n", Q, None, 2, seed="1")
    result = _search(connection, config)
    assert "f" not in _turns(result) and "n" not in _turns(result)
    assert "f" not in result["pairs"] and "n" not in result["pairs"]


def test_history_search_still_finds_the_question(connection, config):
    _exchange(connection, "f", Q, "どの件ですか？", 1)
    result = _search(connection, config, "前に青空展示の整理番号について何を質問した？")
    assert "[user] " + Q in [row["content"] for row in _normal(result)]


def test_identical_non_question_still_collapses_to_newest(connection, config):
    _exchange(connection, "a", "お願いします", "了解しました。", 1, seed="3")
    _exchange(connection, "b", "お願いします", "どれですか？", 2, seed="3")
    result = _search(connection, config, "お願いします")
    rows = [row for row in _normal(result) if row["content"] == "[user] お願いします"]
    assert len(rows) == 1 and rows[0]["turn_id"] == "b"


def test_split_reply_is_judged_by_its_end(connection, config):
    _exchange(connection, "s", Q, None, 1, chunks=["[claude 1/2] どの件ですか？", "[claude 2/2] 45番です。"])
    assert "s" in _turns(_search(connection, config))
    assert processor._reply_tiers(connection, {"s"}) == {"s": 1}
    assert processor._reply_tiers(connection, {"s"}, until="2026-12-11T10:00:01+00:00") == {"s": 3}
