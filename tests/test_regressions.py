import n3memorycore_free_codex

import http.server

import inspect

import io

import json

import os

import re

import shutil

import sqlite3

import subprocess

import sys

import threading

import time

import urllib.error
from concurrent.futures import ThreadPoolExecutor

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient


from n3memorycore_free_codex import n3memory

from n3memorycore_free_codex.core import database, processor

from n3memorycore_free_codex.core.database import (
    get_connection, init_db, insert_memory, search_fts, search_vector, _build_fts_query, get_all_memories,
    count_memories, find_unindexed_memories, get_meta,
)

from n3memorycore_free_codex.core.processor import hybrid_search, render_memory_context, chunk_text, _fmt_saved

from tests.conftest import (
    add, basis, fake_embed, vec_with_cos, FakeModel, use_model, ts_days_ago, TEST_PORT, REAL_HTTP,
)

def _contents(rows=None):
    if rows is not None:
        return [r["content"] for r in rows]
    if not os.path.exists(n3memory.DB_PATH):
        return []
    c = get_connection(n3memory.DB_PATH)
    try:
        return [r["content"] for r in get_all_memories(c)]
    finally:
        c.close()

def _notices():
    try:
        with open(n3memory.NOTICES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except OSError:
        return {}

class TestFtsQuoting:
    def test_symbols_do_not_raise(self, conn):
        add(conn, "plain record")
        for q in ['C:\\Users\\test #tag = @a * $b % AND OR NOT "q"', 'NEAR "x" \x00\x07 ctrl', "a\\b/c|d^e~f+g"]:
            search_fts(conn, q)

    def test_symbol_word_hits(self, conn):
        add(conn, "release note #tag2026 is ready")
        add(conn, "something else")
        assert [h["content"] for h in search_fts(conn, "#tag2026")] == ["release note #tag2026 is ready"]

    def test_fts_exception_does_not_stop_hybrid(self, conn, monkeypatch):
        use_model(monkeypatch, FakeModel({"q": basis(0)}))
        add(conn, "vector hit", basis(0))

        def boom(*a, **k):
            raise sqlite3.OperationalError("fts5: syntax error")
        monkeypatch.setattr(processor, "search_fts", boom)
        assert [r["content"] for r in hybrid_search(conn, "q", _cfg())["results"]] == ["vector hit"]

    def test_words_joined_with_or(self, conn):
        add(conn, "the quick brown fox")
        assert search_fts(conn, "what is the quick fox doing in my database")
        assert " OR " in _build_fts_query("quick fox")

    def test_short_words_dropped(self, conn):
        assert _build_fts_query("AI 東京 is ok") == ""
        assert search_fts(conn, "AI 東京") == []

    def test_query_punctuation_splits_words(self, conn):
        add(conn, "架空の惑星「アルファ9」の気温設定")
        assert search_fts(conn, "「アルファ9」の気温は？")
        q = _build_fts_query("「アルファ9」の気温は？")
        for term in ("アルフ", "ルファ", "ファ9", "の気温", "気温は"):
            assert f'"{term}"' in q

    def test_max_40_terms(self):
        assert len(re.findall(r'"[^"]*"', _build_fts_query(" ".join(f"term{i}" for i in range(80))))) == 40

    def test_cjk_words_split_into_trigrams(self):
        assert _build_fts_query("記憶装置") == '"記憶装" OR "憶装置"'

class TestSearchShaping:
    def test_obsolete_config_keys_do_not_change_search_results(self, conn, cfg, monkeypatch, isolate):
        add(conn, "telescope at the observatory", basis(0), session_id="s", turn_id="a")
        add(conn, "mountain observatory", vec_with_cos(0.94), session_id="s", turn_id="b")
        add(conn, "望遠鏡の設定", vec_with_cos(0.80), session_id="other", turn_id="c")
        add(conn, "the map", session_id="other", turn_id="d")
        monkeypatch.setattr(processor, "compute_time_decay", lambda *args: 1.0)
        query = "the telescope observatory"
        before = hybrid_search(conn, query, cfg, session_id="s", query_vec=basis(0))
        assert len(before["results"]) >= 2
        config = isolate["data"] / "config.json"
        obsolete = {"top_matches_session_max": 1}
        config.write_text(json.dumps({**cfg, **obsolete}), encoding="utf-8")
        loaded = n3memory._load_config()
        assert hybrid_search(conn, query, loaded, session_id="s", query_vec=basis(0)) == before

    @pytest.fixture(autouse=True)
    def _model(self, monkeypatch):
        use_model(monkeypatch, FakeModel({"q": basis(0)}))

    def _strong(self, res):
        return [r["content"] for r in res["results"] if not r["weak"]]

    def test_below_vector_min_cos_dropped(self, conn):
        add(conn, "close", basis(0))
        add(conn, "not close enough", vec_with_cos(0.84))
        assert self._strong(hybrid_search(conn, "q", _cfg(min_results=0))) == ["close"]

    def test_relative_cut(self, conn):
        add(conn, "top", basis(0))
        add(conn, "lower", vec_with_cos(0.86))
        assert self._strong(hybrid_search(conn, "q", _cfg(min_results=0))) == ["top", "lower"]
        assert self._strong(hybrid_search(conn, "q", _cfg(min_results=0, relative_min_score_ratio=0.9))) == ["top"]

    def _versions(self, conn):
        long_v1 = "[claude] setting: " + "alpha " * 30 + "v1"
        long_v2 = "[claude] setting: " + "alpha " * 30 + "v2"
        rep = basis(5)
        add(conn, "[user] make the setting (old)", basis(0), ts=ts_days_ago(5), turn_id="OLD")
        add(conn, long_v1, rep, ts=ts_days_ago(5), turn_id="OLD")
        add(conn, "[user] make the setting (new)", vec_with_cos(0.86), ts=ts_days_ago(1), turn_id="NEW")
        add(conn, long_v2, rep, ts=ts_days_ago(1), turn_id="NEW")

    def test_version_group_survives_relative_cut(self, conn):
        self._versions(conn)
        res = hybrid_search(conn, "q", _cfg(min_results=0, relative_min_score_ratio=0.9))
        assert self._strong(res) == ["[user] make the setting (new)", "[user] make the setting (old)"]

    def test_newer_version_goes_up(self, conn):
        self._versions(conn)
        res = hybrid_search(conn, "q", _cfg(min_results=0))
        assert res["results"][0]["turn_id"] == "NEW"
        assert res["results"][0]["filter_score"] == pytest.approx(0.7)
        res = hybrid_search(conn, "q", _cfg(min_results=0, version_order_enabled=False))
        assert res["results"][0]["turn_id"] == "OLD"

    def test_identical_content_collapsed(self, conn):
        add(conn, "same content", basis(0), ts=ts_days_ago(10))
        add(conn, "same content", basis(0), ts=ts_days_ago(1))
        res = hybrid_search(conn, "q", _cfg(min_results=0))
        assert len(res["results"]) == 1
        newest = get_all_memories(conn)[-1]
        assert res["results"][0]["id"] == newest["id"]

    def test_pair_limits(self, conn):
        for t in "ABCD":
            add(conn, f"[user] question {t}", basis(0), turn_id=t)
            add(conn, f"[claude] answer {t} " + "x" * 30, basis(9), turn_id=t)
        res = hybrid_search(conn, "q", _cfg(min_results=0))
        assert len(res["pairs"]) == 3
        res = hybrid_search(conn, "q", _cfg(min_results=0, pair_max_chars=40))
        assert len(res["pairs"]) == 1
        (t, rows), = res["pairs"].items()
        assert len(rows) == 1 and res["pairs_omitted"] == {t: 1}
        res = hybrid_search(conn, "q", _cfg(min_results=0, pair_max_chars=10))
        assert res["pairs"] == {} and list(res["pairs_omitted"].values()) == [2]

    def test_search_time_bounds_apply_to_supplementary_chunks_and_answer_evidence(self, conn):
        turn = "exchange"
        old = "2026-11-01T00:00:00.000000+00:00"
        current = "2026-11-02T00:00:00.000000+00:00"
        later = "2026-11-03T00:00:00.000000+00:00"
        add(conn, "[claude] The budget was $300.", basis(0), ts=old, turn_id=turn)
        add(conn, "[user] What is the budget?", basis(0), ts=current, turn_id=turn)
        add(conn, "[claude] The budget was $500.", basis(0), ts=later, turn_id=turn)

        result = hybrid_search(conn, "budget", _cfg(min_results=0), since=current, until=current, query_vec=basis(0))
        assert [row["content"] for row in result["results"]] == ["[user] What is the budget?"]
        assert [row["content"] for row in result["pairs"][turn]] == ["[user] What is the budget?"]
        assert result["pairs_omitted"] == {}

        answer = hybrid_search(conn, "What is the budget?", _cfg(min_results=0),
                               since=current, until=current, query_vec=basis(0))
        assert answer["results"]
        assert all(row["weak"] for row in answer["results"])
        assert answer["pairs"] == {}

    def test_other_session_old_record_survives(self, conn):
        add(conn, "current session, low similarity", vec_with_cos(0.86), session_id="cur")
        add(conn, "other session, 30 days, high similarity", vec_with_cos(0.99), ts=ts_days_ago(30), session_id="old")
        res = hybrid_search(conn, "q", _cfg(min_results=0), session_id="cur")
        assert self._strong(res) == ["current session, low similarity", "other session, 30 days, high similarity"]

    def test_other_session_keyword_only_hit_survives(self, conn):
        for i in range(30):
            add(conn, f"filler record {i}", basis(3))
        add(conn, "the zebrafish experiment notes", basis(4), session_id="old")
        res = hybrid_search(conn, "zebrafish", _cfg(min_results=0), session_id="cur")
        assert self._strong(res) == ["the zebrafish experiment notes"]
        assert res["results"][0]["filter_score"] >= 0.2 > res["results"][0]["score"]

    def test_400_day_old_record_returned_alone(self, conn):
        add(conn, "very old but relevant", basis(0), ts=ts_days_ago(400))
        assert self._strong(hybrid_search(conn, "q", _cfg(min_results=0))) == ["very old but relevant"]

    def test_new_and_old_both_returned_new_first(self, conn):
        add(conn, "old relevant", basis(0), ts=ts_days_ago(400))
        add(conn, "new relevant", basis(0), ts=ts_days_ago(1))
        assert self._strong(hybrid_search(conn, "q", _cfg(min_results=0))) == ["new relevant", "old relevant"]

class TestWeakMatches:
    @pytest.fixture(autouse=True)
    def _model(self, monkeypatch):
        use_model(monkeypatch, FakeModel({"q": basis(0)}))

    def _base(self, conn):
        add(conn, "A strong", basis(0))
        add(conn, "B below vmin", vec_with_cos(0.84, other=1))
        add(conn, "C lower", vec_with_cos(0.80, other=2))
        add(conn, "D far", vec_with_cos(0.5, other=3))

    @pytest.mark.parametrize("seed_turns, bonus, expected", [
        (("a", "b"), 0.025, "[user] Amber was found in the attic"),
        (("a", "a"), 0.025, "[user] Spare lantern"),   # one turn alone does not corroborate a word
        (("a", "b"), 0, "[user] Spare lantern"),       # weak_related_bonus 0: filter_score order
    ])
    def test_words_shared_by_distinct_top_turns_lift_a_weak_match(self, conn, seed_turns, bonus, expected):
        add(conn, "[user] Amber marker", vec_with_cos(0.95, other=1), turn_id=seed_turns[0])
        add(conn, "[claude] Amber trail", vec_with_cos(0.94, other=2), turn_id=seed_turns[1])
        add(conn, "[user] Amber was found in the attic", vec_with_cos(0.78, other=3), turn_id="c")
        add(conn, "[user] Spare lantern", vec_with_cos(0.79, other=4), turn_id="d")
        for i in range(8):
            add(conn, f"[user] Inventory item {i}", vec_with_cos(0.70, other=5 + i), turn_id=f"f{i}")
        res = hybrid_search(conn, "q", _cfg(weak_related_bonus=bonus, version_order_enabled=False))
        assert [(r["content"], r["weak"]) for r in res["results"]] == [
            ("[user] Amber marker", False), ("[claude] Amber trail", False), (expected, True)]
        assert "c" not in res["pairs"] and "d" not in res["pairs"]

    def test_weak_related_bonus_default(self):
        assert n3memory.DEFAULT_CONFIG["weak_related_bonus"] == 0.025
        assert processor._cfg(None, "weak_related_bonus") == 0.025

    def test_fill_to_min_results(self, conn):
        self._base(conn)
        res = hybrid_search(conn, "q", _cfg())
        assert [(r["content"], r["weak"]) for r in res["results"]] == [
            ("A strong", False), ("B below vmin", True), ("C lower", True)]

    def test_weak_uses_real_cos(self, conn):
        self._base(conn)
        b = [r for r in hybrid_search(conn, "q", _cfg())["results"] if r["content"] == "B below vmin"][0]
        assert b["cos_sim"] == pytest.approx(0.84, abs=1e-4)
        assert b["filter_score"] == pytest.approx(0.84 * 0.7, abs=1e-4)

    def test_min_results_zero(self, conn):
        self._base(conn)
        assert len(hybrid_search(conn, "q", _cfg(min_results=0))["results"]) == 1

    def test_enough_results_no_fill(self, conn):
        for i in range(3):
            add(conn, f"strong {i}", basis(0))
        add(conn, "B below vmin", vec_with_cos(0.84))
        res = hybrid_search(conn, "q", _cfg())
        assert not any(r["weak"] for r in res["results"]) and len(res["results"]) == 3

    def test_limit_below_min_results(self, conn):
        self._base(conn)
        assert len(hybrid_search(conn, "q", _cfg(search_result_limit=2))["results"]) == 2

    def test_skip_same_content_and_full_turn(self, conn):
        add(conn, "[user] T1 a", basis(0), turn_id="T1")
        add(conn, "[claude] T1 b", basis(0), turn_id="T1")
        add(conn, "[claude] T1 c", vec_with_cos(0.84), turn_id="T1")
        add(conn, "[user] T1 a", vec_with_cos(0.83), turn_id="T9")
        add(conn, "other weak", vec_with_cos(0.80))
        res = hybrid_search(conn, "q", _cfg(version_order_enabled=False))
        assert sorted((r["content"], r["weak"]) for r in res["results"]) == [
            ("[claude] T1 b", False), ("[user] T1 a", False), ("other weak", True)]
        assert res["results"][-1]["content"] == "other weak"

    def test_orthogonal_not_added(self, conn):
        add(conn, "A strong", basis(0))
        add(conn, "orthogonal", basis(7))
        assert [r["content"] for r in hybrid_search(conn, "q", _cfg())["results"]] == ["A strong"]

    def test_weak_not_used_for_pairs(self, conn):
        add(conn, "A strong", basis(0))
        add(conn, "[user] weak turn", vec_with_cos(0.84), turn_id="W")
        res = hybrid_search(conn, "q", _cfg())
        assert res["results"][1]["weak"] and res["pairs"] == {}

    def test_empty_query_returns_nothing(self, conn):
        self._base(conn)
        assert hybrid_search(conn, "", _cfg())["results"] == []

    def test_search_endpoint_flags_weak(self, conn, cfg):
        self._base(conn)
        n3memory._SERVER_STATE["cfg"] = {**cfg, **n3memory.SPEC_SEARCH_SETTINGS}
        res = n3memory.api_search(n3memory.SearchRequest(query="q"))
        assert [r["weak"] for r in res["results"]] == [False, True, True]

class TestRender:
    def _data(self, weak=True, strong=True):
        rows = []
        if strong:
            rows.append({"id": "1", "content": "strong row", "score": 0.81, "timestamp": "2026-11-13T01:34:00+00:00",
                         "turn_id": "T1", "weak": False, "agent_name": "claude-code"})
        if weak:
            rows.append({"id": "2", "content": "weak row", "score": 0.41, "timestamp": "2025-08-02T12:15:00+00:00",
                         "turn_id": None, "weak": True, "agent_name": None})
        return {"results": rows, "pairs": {"T1": [{"id": "1", "content": "[user] q", "timestamp":
                                                    "2026-11-13T01:34:00+00:00"}]},
                "pairs_omitted": {"T1": 2}}

    def test_saved_is_local_time(self):
        local = datetime(2026, 11, 13, 1, 34, tzinfo=timezone.utc).astimezone()
        assert _fmt_saved("2026-11-13T01:34:56+00:00") == f"{local:%Y-%m-%d %H:%M} (UTC{local:%z})"

    def test_version_sentence(self):
        out = render_memory_context("q", self._data())
        assert "the one with the newest `saved` time is the current one" in out

    def test_omitted_line_names_show_turn(self):
        out = render_memory_context("q", self._data())
        assert "_(2 more chunk(s) of this exchange omitted. Full text: " \
               "`python -m n3memorycore_free_codex.n3memory --show-turn T1`)_" in out

    def test_notice_comes_first(self):
        out = render_memory_context("q", self._data(), notices=["fix me"])
        lines = out.splitlines()
        assert lines[0] == "# Recalled Memory Context" and lines[1] == "Search query: q"
        assert lines[3] == "> ⚠️ N3MC notice: fix me"

    def test_weak_between_top_and_pairs(self):
        out = render_memory_context("q", self._data())
        top = out.index("## Top matches (use these to answer the question)")
        weak = out.index("## Possibly related (weak matches — may be unrelated)")
        pairs = out.index("## Previous matching Q-A exchanges (supplementary context)")
        assert top < weak < pairs
        assert "## [1] score=0.8100" in out and "## [2] score=0.4100" in out
        assert out[weak:].split("\n")[2].endswith(" -")

    def test_no_top_matches_with_weak(self):
        out = render_memory_context("q", self._data(strong=False))
        assert "## Top matches" not in out
        assert out.index("_No relevant memories found._") < out.index("## Possibly related")
        assert "## [1] score=0.4100" in out

    def test_no_weak_heading_without_weak(self):
        assert "Possibly related" not in render_memory_context("q", self._data(weak=False))

class TestServerDecision:
    def test_decisions(self):
        h = _own_health()
        assert n3memory._health_decision(h) == "ok"
        assert n3memory._health_decision({**h, "code_version": "0" * 16}) == "stale"
        assert n3memory._health_decision({**h, "root": "/somewhere/else"}) == "foreign"
        assert n3memory._health_decision({"status": "ok"}) == "legacy"
        assert n3memory._health_decision(None) == "none"

    def test_legacy_unverifiable_is_foreign(self, monkeypatch):
        n3memory._load_config()
        _serve_health(monkeypatch, {TEST_PORT: {"status": "ok"}})
        monkeypatch.setattr(n3memory, "_is_own_server_process", lambda pid=None, port=None: False)
        assert n3memory.ensure_server() is False
        assert n3memory._FOREIGN_SERVER_ROOT == n3memory.LEGACY_ROOT
        assert "port_conflict" in _notices()

    def test_shutdown_used_first(self, monkeypatch):
        stale = {**_own_health(), "code_version": "0" * 16}
        _serve_health(monkeypatch, {TEST_PORT: stale})
        calls = []
        monkeypatch.setattr(n3memory, "_request_shutdown", lambda port=None: calls.append(("shutdown", port)) or True)
        monkeypatch.setattr(n3memory, "_wait_port_free", lambda port: True)
        monkeypatch.setattr(n3memory, "_is_own_server_process", lambda *a, **k: calls.append("psutil") or True)
        monkeypatch.setattr(n3memory, "_start_server", lambda cfg: calls.append("start") or True)
        assert n3memory.ensure_server() is True
        assert calls == [("shutdown", TEST_PORT), "start"]

    def test_shutdown_root_mismatch_403(self, monkeypatch):
        monkeypatch.setattr(n3memory, "_exit_server", lambda: None)
        with _client() as c:
            assert c.post("/shutdown", json={"root": "/not/this/folder"}).status_code == 403
            assert c.post("/shutdown", json={"root": n3memory.HOME_DIR}).json() == {"status": "ok"}

    def test_dead_pid_file_does_not_wait(self, monkeypatch):
        with open(n3memory.PID_FILE, "w") as f:
            f.write("99999991")
        started, waited = [], []
        monkeypatch.setattr(n3memory, "_start_server", lambda cfg: started.append(1) or True)
        monkeypatch.setattr(n3memory, "_wait_for_starting", lambda cfg: waited.append(1) or False)
        assert n3memory.ensure_server(n3memory._load_config()) is True
        assert started == [1] and waited == [] and not os.path.exists(n3memory.PID_FILE)

    def _other_port_setup(self, monkeypatch, other_health):
        n3memory._load_config()
        with open(n3memory.PID_FILE, "w") as f:
            f.write("4242")
        _serve_health(monkeypatch, {TEST_PORT + 1: other_health})
        monkeypatch.setattr(n3memory, "_pid_status", lambda pid, age: "starting")
        monkeypatch.setattr(n3memory, "_listening_ports", lambda pid: {TEST_PORT + 1})
        monkeypatch.setattr(n3memory, "_wait_pid_exit", lambda pid, seconds=15: None)
        calls = []
        monkeypatch.setattr(n3memory, "_request_shutdown", lambda port=None: calls.append(("shutdown", port)) or True)
        monkeypatch.setattr(n3memory, "_start_server", lambda cfg: calls.append("start") or True)
        monkeypatch.setattr(n3memory, "_wait_for_starting", lambda cfg: calls.append("wait") or False)
        return calls

    def test_server_on_other_port_is_moved(self, monkeypatch):
        calls = self._other_port_setup(monkeypatch, {**_own_health(), "pid": 4242})
        assert n3memory.ensure_server() is True
        assert calls == [("shutdown", TEST_PORT + 1), "start"]
        assert not os.path.exists(n3memory.PID_FILE)

    def test_other_root_on_other_port_untouched(self, monkeypatch):
        calls = self._other_port_setup(monkeypatch, {"status": "ok", "root": "/other", "code_version": "x", "pid": 4242})
        assert n3memory.ensure_server() is False
        assert calls == ["wait"]

    def test_host_check_uses_the_listening_port(self, isolate):
        with _client(TEST_PORT) as c:
            cfgfile = isolate["data"] / "config.json"
            data = json.loads(cfgfile.read_text(encoding="utf-8"))
            data["server_port"] = TEST_PORT + 10
            cfgfile.write_text(json.dumps(data), encoding="utf-8")
            assert c.get("/health").status_code == 200
            r = c.get("/health", headers={"Host": f"127.0.0.1:{TEST_PORT + 10}"})
            assert r.status_code == 403

class TestNotices:
    @pytest.mark.parametrize("bad", ["yesterday", {"x": 1}, True])
    def test_broken_last_shown(self, bad):
        with open(n3memory.NOTICES_FILE, "w", encoding="utf-8") as f:
            json.dump({"k": {"message": "hello", "last_shown": bad}}, f)
        assert n3memory._take_notices() == ["hello"]
        shown = _notices()["k"]["last_shown"]
        assert isinstance(shown, float) and abs(shown - time.time()) < 60
        assert n3memory._take_notices() == []

class TestServerStart:
    @pytest.fixture(autouse=True)
    def _cfg(self, isolate):
        n3memory._load_config()

    def test_wait_is_bounded_by_the_clock(self, monkeypatch):
        # A server that accepts but never answers /health: every check runs into its timeout.
        # The wait must end after SERVER_WAIT_SECONDS of clock time, not after 120 checks.
        clock = {"t": 1000.0}
        timeouts = []

        def slow_get(path, timeout=5, port=None):
            timeouts.append(timeout)
            clock["t"] += timeout
            raise urllib.error.URLError("timed out")
        monkeypatch.setattr(n3memory.time, "monotonic", lambda: clock["t"])
        monkeypatch.setattr(n3memory, "_get", slow_get)
        monkeypatch.setattr(n3memory, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
        start = clock["t"]
        assert n3memory._wait_for_starting(n3memory._CFG) is False
        assert clock["t"] - start <= n3memory.SERVER_WAIT_SECONDS + n3memory.POLL_INTERVAL
        assert len(timeouts) < 20 and max(timeouts) <= n3memory.HEALTH_TIMEOUT
        clock["t"] = start = 5000.0
        timeouts.clear()
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: FakeProc())
        assert n3memory._start_server(n3memory._CFG) is False
        assert clock["t"] - start <= n3memory.SERVER_WAIT_SECONDS + n3memory.POLL_INTERVAL

    def test_child_exit_stops_waiting(self, monkeypatch):
        spawned = []
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: spawned.append(kw) or FakeProc(rc=3))
        assert n3memory.ensure_server() is False
        msg = _notices()["server_start_failed"]["message"]
        assert "exit code 3" in msg and n3memory.SERVER_LOG in msg
        assert os.path.exists(n3memory.SERVER_START_FAILED)
        assert not os.path.exists(n3memory.PID_FILE)
        assert len(spawned) == 1

    def test_no_new_start_within_5_minutes(self, monkeypatch):
        with open(n3memory.SERVER_START_FAILED, "w") as f:
            f.write("x")
        spawned = []
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: spawned.append(1) or FakeProc())
        assert n3memory.ensure_server() is False and spawned == []

    def test_later_success_clears_notice_and_marker(self, monkeypatch):
        with open(n3memory.SERVER_START_FAILED, "w") as f:
            f.write("x")
        old = time.time() - 600
        os.utime(n3memory.SERVER_START_FAILED, (old, old))
        n3memory._notify("server_start_failed", "failed before")
        state = {"up": False}
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: state.update(up=True) or FakeProc())
        _serve_health(monkeypatch, lambda port: _own_health() if state["up"] else None)
        assert n3memory.ensure_server() is True
        assert "server_start_failed" not in _notices()
        assert not os.path.exists(n3memory.SERVER_START_FAILED)

    def test_still_starting_not_replaced(self, monkeypatch):
        with open(n3memory.PID_FILE, "w") as f:
            f.write("4242")
        monkeypatch.setattr(n3memory, "_pid_status", lambda pid, age: "starting")
        monkeypatch.setattr(n3memory, "_listening_ports", lambda pid: set())
        spawned = []
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: spawned.append(1) or FakeProc())
        assert n3memory.ensure_server() is False
        assert n3memory._NO_SERVER_REASON == "the memory server is still starting"
        assert spawned == [] and open(n3memory.PID_FILE).read() == "4242"

    def test_popen_flags_and_server_log(self, monkeypatch):
        seen = {}

        def spawn(cmd, **kw):
            seen.update(kw, cmd=cmd)
            return FakeProc(rc=1)
        monkeypatch.setattr(n3memory, "_spawn", spawn)
        n3memory.ensure_server()
        assert seen["cmd"][-3:] == ["-m", "n3memorycore_free_codex.n3memory", "--run-server"]
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            assert seen["creationflags"] & flags == flags
        else:
            assert seen["start_new_session"] is True
        assert os.path.abspath(seen["stderr"].name) == os.path.abspath(n3memory.SERVER_LOG)
        assert seen["stdout"] == subprocess.DEVNULL and seen["stdin"] == subprocess.DEVNULL
        assert n3memory._same_path(seen["env"]["N3MC_FREE_CODEX_HOME"], n3memory.HOME_DIR)

    def test_two_concurrent_ensure_server_spawn_once(self, monkeypatch):
        state = {"spawns": 0}
        lock = threading.Lock()

        def spawn(cmd, **kw):
            with lock:
                state["spawns"] += 1
            time.sleep(0.2)
            return FakeProc(pid=4243)
        monkeypatch.setattr(n3memory, "_spawn", spawn)
        monkeypatch.setattr(n3memory, "_sleep", lambda s: time.sleep(0.01))
        monkeypatch.setattr(n3memory, "_is_own_server_process", lambda pid=None, port=None: True)
        monkeypatch.setattr(n3memory, "_listening_ports", lambda pid: set())
        _serve_health(monkeypatch, lambda port: _own_health() if state["spawns"] else None)
        threads = [threading.Thread(target=n3memory.ensure_server) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert state["spawns"] == 1

    def test_popen_exception_releases_reservation(self, monkeypatch):
        n3memory.ensure_server()  # the autouse _spawn raises
        assert not os.path.exists(n3memory.PID_FILE)
        state = {"up": False}
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: state.update(up=True) or FakeProc())
        _serve_health(monkeypatch, lambda port: _own_health() if state["up"] else None)
        assert n3memory.ensure_server() is True

    def test_loser_does_not_rewrite_pid_file(self, monkeypatch):
        with open(n3memory.PID_FILE, "w") as f:
            f.write("12345")
        monkeypatch.setattr(n3memory, "_pid_status", lambda pid, age: "starting")
        spawned = []
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: spawned.append(1) or FakeProc())
        assert n3memory._start_server(n3memory._CFG) is False
        assert spawned == [] and open(n3memory.PID_FILE).read() == "12345"

    def test_empty_young_pid_file_is_starting(self, monkeypatch):
        open(n3memory.PID_FILE, "w").close()
        spawned = []
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: spawned.append(1) or FakeProc())
        assert n3memory.ensure_server() is False
        assert spawned == [] and os.path.exists(n3memory.PID_FILE)
        old = time.time() - 120
        os.utime(n3memory.PID_FILE, (old, old))
        n3memory.ensure_server()
        assert spawned == [1]

    def test_cwd_is_the_data_folder(self, monkeypatch, tmp_path):
        seen = {}
        monkeypatch.setattr(n3memory, "_spawn", lambda cmd, **kw: seen.update(kw) or FakeProc(rc=1))
        monkeypatch.chdir(tmp_path)
        n3memory.ensure_server()
        assert n3memory._same_path(seen["cwd"], n3memory.HOME_DIR)
        os.remove(n3memory.SERVER_START_FAILED)
        monkeypatch.chdir(str(__import__("pathlib").Path(n3memory.__file__).resolve().parents[1]))
        n3memory.ensure_server()
        assert n3memory._same_path(seen["cwd"], str(__import__("pathlib").Path(n3memory.__file__).resolve().parents[1]))

class TestConfig:
    def _write(self, isolate, data):
        p = isolate["data"] / "config.json"
        p.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        return p

    @pytest.mark.parametrize("key,value", [
        ("connect_server_port", "18520"), ("connect_server_port", True),
        ("connect_server_port", 99999999), ("connect_server_root", 123),
        ("connect_server_root", "relative/path"),
    ])
    def test_invalid_connection_setting_warns_and_preserves_config_bytes(self, isolate, key, value):
        valid = {"connect_server_port": 18520, "connect_server_root": str(isolate["tmp"])}
        invalid = dict(valid, **{key: value})
        source = self._write(isolate, invalid)
        before = source.read_bytes()
        cfg = n3memory._load_config()
        assert cfg[key] is None
        assert n3memory._connected_target(cfg) is None
        assert key in _notices()["config_type"]["message"]
        assert "connection_incomplete" in _notices()
        assert n3memory._save_record("standalone record", cfg, False) == ("ok", None)
        assert source.read_bytes() == before
        self._write(isolate, valid)
        assert n3memory._connected_target(n3memory._load_config()) == (18520, str(isolate["tmp"]))
        assert not {"config_type", "connection_incomplete"} & _notices().keys()

    def test_unreadable_not_overwritten(self, isolate):
        p = self._write(isolate, b"{ not json")
        cfg = n3memory._load_config()
        assert p.read_bytes() == b"{ not json"
        assert cfg["server_port"] == 18526
        assert "config_unreadable" in _notices()

    def test_wrong_type_only_that_key(self, isolate):
        p = self._write(isolate, {"vector_min_cos": "0.83", "server_port": TEST_PORT})
        cfg = n3memory._load_config()
        assert cfg["vector_min_cos"] == n3memory.DEFAULT_CONFIG["vector_min_cos"] and cfg["server_port"] == TEST_PORT
        assert "vector_min_cos" in _notices()["config_type"]["message"]
        assert json.loads(p.read_text(encoding="utf-8"))["vector_min_cos"] == "0.83"

    def test_fixing_clears_notices(self, isolate):
        self._write(isolate, b"{ not json")
        n3memory._load_config()
        self._write(isolate, {"vector_min_cos": "0.83"})
        n3memory._load_config()
        assert "config_unreadable" not in _notices()
        self._write(isolate, {"vector_min_cos": 0.83})
        n3memory._load_config()
        assert "config_type" not in _notices()

    def test_whitespace_and_key_order_keep_code_version(self):
        a = n3memory.compute_code_version(b'{"a": 1, "b": 2}')
        assert a == n3memory.compute_code_version(b'{\n  "b": 2,\n  "a": 1\n}\n')
        assert a != n3memory.compute_code_version(b'{"a": 1, "b": 3}')

    @pytest.mark.parametrize("key,value", [("search_query_max_chars", 2000.0), ("half_life_days", 0),
                                           ("server_port", 70000), ("server_port", -1), ("min_score", 1.5),
                                           ("min_results", -1), ("min_results", 1.5),
                                           ("search_result_limit", 1366)])
    def test_out_of_range_ignored(self, isolate, key, value):
        self._write(isolate, {key: value})
        cfg = n3memory._load_config()
        assert cfg[key] == n3memory.DEFAULT_CONFIG[key]
        assert key in _notices()["config_type"]["message"]

    @pytest.mark.parametrize("key,value", [("min_results", 0), ("search_result_limit", 1365)])
    def test_edge_values_accepted(self, isolate, key, value):
        self._write(isolate, {key: value})
        assert n3memory._load_config()[key] == value
        assert "config_type" not in _notices()

    def test_k_4095_vector_search_works(self, conn):
        add(conn, "x", basis(0))
        assert search_vector(conn, basis(0), 3 * 1365)

    def test_missing_file_exclusive_create(self, isolate, monkeypatch):
        p = isolate["data"] / "config.json"
        p.unlink()
        theirs = {"owner_id": "their-owner", "local_id": "their-local", "server_port": TEST_PORT}

        def other_process_wins():
            p.write_text(json.dumps(theirs), encoding="utf-8")
            return None, None
        monkeypatch.setattr(n3memory, "_recover_ids_from_db", other_process_wins)
        cfg = n3memory._load_config()
        assert cfg["owner_id"] == "their-owner"
        assert json.loads(p.read_text(encoding="utf-8"))["owner_id"] == "their-owner"

    def test_update_uses_os_replace(self, isolate, monkeypatch):
        replaced = []
        real = os.replace
        monkeypatch.setattr(n3memory.os, "replace", lambda a, b: replaced.append(b) or real(a, b))
        n3memory._load_config()
        assert os.path.abspath(n3memory.CONFIG_FILE) in [os.path.abspath(x) for x in replaced]

    def test_two_processes_end_with_disk_ids(self, isolate):
        self._write(isolate, {"server_port": TEST_PORT + 5, "min_score": 0.25})
        code = ("from n3memorycore_free_codex import n3memory; c = n3memory._load_config(); "
                "print(c['owner_id'], c['local_id'])")
        env = os.environ.copy()
        env["N3MC_FREE_CODEX_HOME"] = str(isolate["data"])
        procs = [subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True)
                 for _ in range(2)]
        outs = [p.communicate(timeout=120)[0].split() for p in procs]
        disk = json.loads((isolate["data"] / "config.json").read_text(encoding="utf-8"))
        for owner, local in outs:
            assert owner == disk["owner_id"] and local == disk["local_id"]
        assert disk["server_port"] == TEST_PORT + 5 and disk["min_score"] == 0.25

    def test_server_and_client_versions(self, isolate):
        self._write(isolate, {"server_port": TEST_PORT})  # keys get filled by whoever reads first
        with _client() as c:
            health = c.get("/health").json()
            n3memory._load_config()
            assert n3memory._health_decision(health) == "ok"
            data = json.loads((isolate["data"] / "config.json").read_text(encoding="utf-8"))
            data["vector_min_cos"] = 0.83
            self._write(isolate, data)
            n3memory._load_config()
            assert n3memory._health_decision(c.get("/health").json()) == "stale"
        n3memory._SERVER_STATE.update(cfg=None, code_version=None, port=None)
        with _client() as c:
            assert n3memory._health_decision(c.get("/health").json()) == "ok"

    def test_paths_py_change_changes_version(self, tmp_path):
        pkg = tmp_path / "pkgcopy"
        shutil.copytree(os.path.dirname(n3memorycore_free_codex.__file__), pkg,
                        ignore=shutil.ignore_patterns("__pycache__"))
        before = n3memory.compute_code_version(b"{}", pkg_dir=str(pkg))
        with open(pkg / "paths.py", "a", encoding="utf-8") as f:
            f.write("\n# changed\n")
        assert n3memory.compute_code_version(b"{}", pkg_dir=str(pkg)) != before

class TestPurifyBeforeChunk:
    def test_long_user_prompt_stores_prose_but_neither_code_block(self, monkeypatch):
        middle = "Explanation between the two code blocks. " * 6
        msg = "Intro.\n```py\n" + "first_code_call()\n" * 12 + "```\n" + middle
        msg += "\n```js\n" + "secondCodeCall();\n" * 12 + "```\nOutro."
        assert len(msg) > 500
        _stdin(monkeypatch, {"session_id": "s", "turn_id": "t", "prompt": msg})
        assert n3memory.main(["--hook-submit"]) == 0
        assert _contents() == [f"[user] Intro.\n[code omitted]\n{middle}\n[code omitted]\nOutro."]

    def test_text_between_blocks_kept(self, monkeypatch):
        middle = "This explanation between the two blocks must be kept. " * 4
        msg = ("Intro text.\n```python\n" + "print('first')\n" * 10 + "```\n" + middle + "\n```js\n"
               + "console.log('second');\n" * 10 + "```\nOutro.")
        assert len(msg) > 500
        _stdin(monkeypatch, {"session_id": "s", "turn_id": "t", "last_assistant_message": msg})
        n3memory.main(["--save-claude-turn"])
        joined = " ".join(_contents())
        assert "must be kept" in joined and "Outro." in joined
        assert "print(" not in joined and "console.log" not in joined

    def test_long_code_block_replaced(self, monkeypatch):
        msg = "See:\n```\n" + "x = 1\n" * 100 + "```\nend"
        _stdin(monkeypatch, {"session_id": "s", "turn_id": "t", "last_assistant_message": msg})
        n3memory.main(["--save-claude-turn"])
        assert _contents() == ["[claude] See:\n[code omitted]\nend"]

class TestChunkSentences:
    def test_japanese_split_after_sentence_end(self):
        text = "".join(f"これは{i}番目の文で、内容はとくにありません。" for i in range(40)) + "最後です！本当に？"
        chunks = chunk_text(text)
        assert len(chunks) > 1
        for c in chunks[:-1]:
            assert c[-1] in "。！？"

class TestTimeBounds:
    def test_date_only_since_is_local_midnight(self):
        expected = datetime(2026, 11, 13).astimezone(timezone.utc).isoformat(timespec="microseconds")
        assert n3memory._parse_time_bound("2026-11-13") == expected

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="the process time zone cannot be changed here")
    def test_date_only_in_a_fixed_zone(self, monkeypatch):
        monkeypatch.setenv("TZ", "Asia/Tokyo")
        time.tzset()
        try:
            assert n3memory._parse_time_bound("2026-11-13") == "2026-11-12T15:00:00.000000+00:00"
        finally:
            monkeypatch.delenv("TZ")
            time.tzset()

    def test_offset_kept(self):
        assert n3memory._parse_time_bound("2026-11-13T09:00+09:00") == "2026-11-13T00:00:00.000000+00:00"
        assert n3memory._parse_time_bound("2026-11-13T09:00Z") == "2026-11-13T09:00:00.000000+00:00"

    def test_t_and_space_same(self):
        assert n3memory._parse_time_bound("2026-11-13T09:00:00") == n3memory._parse_time_bound("2026-11-13 09:00:00")

    def test_until_end_of_day(self):
        expected = datetime(2026, 11, 13, 23, 59, 59, 999999).astimezone(timezone.utc).isoformat(timespec="microseconds")
        assert n3memory._parse_time_bound("2026-11-13", is_until=True) == expected

    def test_unreadable_exit_2(self, capsys):
        assert n3memory.cmd_search("x", since="yesterday") == 2
        assert "--since: cannot read 'yesterday' (use 2026-11-13 or 2026-11-13T09:00)" in capsys.readouterr().err
        assert n3memory.cmd_search("x", since="2026-13-01") == 2

    def test_since_after_until(self, capsys):
        assert n3memory.cmd_search("x", since="2026-11-14", until="2026-11-13") == 2
        assert "--since is later than --until" in capsys.readouterr().err

    def test_astimezone_oserror(self, monkeypatch):
        def broken(dt):
            raise OSError(22, "Invalid argument")
        monkeypatch.setattr(n3memory, "_astimezone_utc", broken)
        assert n3memory._parse_time_bound("1969-01-01") == "1969-01-01T00:00:00.000000+00:00"
        assert n3memory._parse_time_bound("9999-12-31", is_until=True).startswith("9999-12-31T23:59:59")

    def test_search_endpoint_400(self):
        with _client() as c:
            assert c.post("/search", json={"query": "x", "since": "yesterday"}).status_code == 400

class TestDbCorrupt:
    def _garbage(self, with_sidecars=True):
        with open(n3memory.DB_PATH, "wb") as f:
            f.write(b"this is not a database at all" * 200)
        if with_sidecars:
            for suf in ("-wal", "-shm"):
                with open(n3memory.DB_PATH + suf, "wb") as f:
                    f.write(b"sidecar" + suf.encode())

    def _backups(self):
        return sorted(p for p in os.listdir(n3memory.MEMORY_DIR) if re.match(r"n3memory\.db\.corrupt-\d{14}(-\d+)?\.bak$", p))

    def test_two_corruptions_two_backups(self):
        self._garbage()
        n3memory._connect_checked("quick_check").close()
        self._garbage()
        n3memory._connect_checked("quick_check").close()
        backups = self._backups()
        assert len(backups) == 2
        for b in backups:
            for suf in ("-wal", "-shm"):
                assert os.path.exists(os.path.join(n3memory.MEMORY_DIR, b + suf))
        assert "db_corrupt" in _notices()
        assert not [p for p in os.listdir(n3memory.MEMORY_DIR) if p.endswith(".n3mc-hold")]

    def _sidecars(self):
        for suf in ("-wal", "-shm"):
            with open(n3memory.DB_PATH + suf, "wb") as f:
                f.write(b"live" + suf.encode() * 100)

    def test_existing_hold_left_unchanged(self, monkeypatch):
        self._sidecars()
        before = {}
        for suf in ("-wal", "-shm"):
            side = n3memory.DB_PATH + suf
            try:
                os.link(side, side + ".n3mc-hold")
            except PermissionError:
                pytest.skip("this sandbox cannot create a real hard link")
            with open(side, "rb") as f:
                before[suf] = f.read()
        writes = []
        real_replace = os.replace
        monkeypatch.setattr(n3memory.os, "replace", lambda s, d: writes.append(d) or real_replace(s, d))
        monkeypatch.setattr(n3memory.os, "link", lambda *a: (_ for _ in ()).throw(OSError("no links")))
        holds = n3memory._make_holds()
        assert len(holds) == 2 and not writes
        for suf in ("-wal", "-shm"):
            side = n3memory.DB_PATH + suf
            assert os.path.samefile(side, side + ".n3mc-hold")
            with open(side, "rb") as f:
                assert f.read() == before[suf]

    def test_copy_hold_through_temp_name(self, monkeypatch):
        self._sidecars()
        monkeypatch.setattr(n3memory.os, "link", lambda *a: (_ for _ in ()).throw(OSError("no links")))
        # The copy must not go through shutil.copy2 (on Windows it blocks other connections
        # from opening the live -shm for writing).
        monkeypatch.setattr(n3memory.shutil, "copy2", lambda *a, **k: (_ for _ in ()).throw(AssertionError("copy2 used")))
        moves = []
        real_replace = os.replace
        monkeypatch.setattr(n3memory.os, "replace", lambda s, d: moves.append((s, d)) or real_replace(s, d))
        holds = n3memory._make_holds()
        assert len(holds) == 2
        assert len(moves) == 2
        for src, dst in moves:
            assert dst.endswith(".n3mc-hold") and src.endswith(".tmp") and src != dst
            assert os.path.dirname(os.path.abspath(src)) == os.path.dirname(os.path.abspath(dst))
        assert sorted(d for _, d in moves) == sorted(n3memory.DB_PATH + suf + ".n3mc-hold" for suf in ("-wal", "-shm"))
        for suf in ("-wal", "-shm"):
            side = n3memory.DB_PATH + suf
            assert not os.path.samefile(side, side + ".n3mc-hold")
            with open(side, "rb") as a, open(side + ".n3mc-hold", "rb") as b:
                assert a.read() == b.read()
        assert not [p for p in os.listdir(n3memory.MEMORY_DIR) if p.endswith(".tmp")]
        n3memory._drop_holds()
        assert not [p for p in os.listdir(n3memory.MEMORY_DIR) if p.endswith(".n3mc-hold")]

    def test_hold_made_at_same_moment_kept_as_link(self, monkeypatch):
        # Another opening links the hold between our exists() check and our os.link().
        self._sidecars()
        before = {}
        for suf in ("-wal", "-shm"):
            with open(n3memory.DB_PATH + suf, "rb") as f:
                before[suf] = f.read()
        real_link = os.link

        def link_then_exists(src, dst):
            try:
                real_link(src, dst)
            except PermissionError:
                # Exercise the competing-writer branch without requiring sandbox hard-link access.
                shutil.copyfile(src, dst)
            raise FileExistsError(dst)

        monkeypatch.setattr(n3memory.os, "link", link_then_exists)
        moves = []
        real_replace = os.replace
        monkeypatch.setattr(n3memory.os, "replace", lambda s, d: moves.append(d) or real_replace(s, d))
        holds = n3memory._make_holds()
        assert len(holds) == 2 and not moves
        for suf in ("-wal", "-shm"):
            side = n3memory.DB_PATH + suf
            assert os.path.exists(side + ".n3mc-hold")
            with open(side, "rb") as f:
                assert f.read() == before[suf]
        assert not [p for p in os.listdir(n3memory.MEMORY_DIR) if p.endswith(".tmp")]

    @pytest.mark.parametrize("suf", ["-wal", "-shm"])
    def test_sidecar_move_failure_keeps_hold_and_retries(self, monkeypatch, suf):
        self._garbage()
        with open(n3memory.DB_PATH + suf, "rb") as f:
            original = f.read()
        real_replace = os.replace
        failing = {"on": True}

        def replace(src, dst):
            if failing["on"] and re.search(r"\.corrupt-\d{14}(-\d+)?\.bak" + re.escape(suf) + "$", str(dst)):
                raise PermissionError(13, "injected", str(dst))
            return real_replace(src, dst)

        monkeypatch.setattr(n3memory.os, "replace", replace)
        with pytest.raises(n3memory.QuarantineIncomplete):
            n3memory._connect_checked("quick_check")
        backups = self._backups()
        assert len(backups) == 1
        backup = os.path.join(n3memory.MEMORY_DIR, backups[0])
        assert not os.path.exists(backup + suf)
        # the old sidecar is kept (live name or hold) and no new DB was opened over it
        kept = [p for p in (n3memory.DB_PATH + suf, n3memory.DB_PATH + suf + ".n3mc-hold") if os.path.exists(p)]
        assert kept
        with open(kept[0], "rb") as f:
            held = f.read()
        if suf == "-wal":  # SQLite rewrites the -shm (an index) through the hard link; the WAL is data
            assert held == original
        assert not os.path.exists(n3memory.DB_PATH)
        msg = _notices()["db_quarantine_incomplete"]["message"]
        assert backup in msg and (backup + suf) in msg
        assert "db_corrupt" not in _notices()
        # a direct save in this state fails and still does not create the DB
        assert n3memory._buffer_direct("while pending", n3memory._load_config()) == "error"
        assert not os.path.exists(n3memory.DB_PATH)
        # the cause is gone: the next opening finishes the same backup and goes on
        failing["on"] = False
        n3memory._connect_checked(None).close()
        assert self._backups() == backups
        with open(backup + suf, "rb") as f:
            assert f.read() == held
        other = "-shm" if suf == "-wal" else "-wal"
        assert os.path.exists(backup + other)
        assert not [p for p in os.listdir(n3memory.MEMORY_DIR) if p.endswith(".n3mc-hold")]
        assert "db_quarantine_incomplete" not in _notices() and "db_corrupt" in _notices()
        assert n3memory._buffer_direct("after retry", n3memory._load_config()) == "ok"

    def test_resume_before_main_db_move(self):
        self._garbage()
        backup = n3memory.DB_PATH + ".corrupt-20261201120000.bak"
        n3memory._write_pending(backup)
        n3memory._open_db().close()
        with open(backup, "rb") as f:
            assert f.read() == b"this is not a database at all" * 200
        with open(backup + "-wal", "rb") as f:
            assert f.read() == b"sidecar-wal"

    def test_resume_keeps_already_moved_wal(self):
        self._garbage()
        backup = n3memory.DB_PATH + ".corrupt-20261201120000.bak"
        n3memory._write_pending(backup)
        os.replace(n3memory.DB_PATH, backup)
        wal = n3memory.DB_PATH + "-wal"
        with open(wal + ".n3mc-hold", "wb") as f:
            f.write(b"earlier snapshot")
        os.replace(wal, backup + "-wal")
        n3memory._open_db().close()
        with open(backup + "-wal", "rb") as f:
            assert f.read() == b"sidecar-wal"

    def test_quick_check_once_per_process(self, monkeypatch, cfg):
        seen = []
        real = n3memory._connect_checked
        monkeypatch.setattr(n3memory, "_connect_checked", lambda pragma=None: seen.append(pragma) or real(pragma))
        n3memory._buffer_direct("one", cfg)
        n3memory._buffer_direct("two", cfg)
        assert seen == ["quick_check", None]

    def test_garbage_file_on_direct_save(self, cfg):
        self._garbage(with_sidecars=False)
        assert n3memory._buffer_direct("after corruption", cfg) == "ok"
        assert len(self._backups()) == 1 and "db_corrupt" in _notices()
        assert _contents() == ["after corruption"]

    def test_garbage_file_on_startup(self):
        self._garbage(with_sidecars=False)
        with _client():
            pass
        assert len(self._backups()) == 1 and "db_corrupt" in _notices()

    def test_damaged_first_page(self, conn):
        add(conn, "record")
        conn.close()
        with open(n3memory.DB_PATH, "r+b") as f:
            f.write(b"\x00" * 100)
        n3memory._connect_checked("integrity_check").close()
        assert len(self._backups()) == 1

    def test_not_corruption(self):
        assert not n3memory._is_corruption_error(sqlite3.OperationalError("database is locked"))
        assert not n3memory._is_corruption_error(sqlite3.OperationalError("database disk image is malformed"))
        assert not n3memory._is_corruption_error(RuntimeError("sqlite-vec ... Recovery: pip install sqlite-vec"))
        assert n3memory._is_corruption_error(sqlite3.DatabaseError("file is not a database"))
        assert n3memory._is_corruption_error(sqlite3.DatabaseError("database disk image is malformed"))

def _cfg(**overrides):
    return {**n3memory.DEFAULT_CONFIG, **n3memory.SPEC_SEARCH_SETTINGS, **overrides}


def _stdin(monkeypatch, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))

def _own_health(pid=4242):
    n3memory._load_config()
    return {"status": "ok", "root": n3memory.HOME_DIR, "code_version": n3memory._client_code_version(), "pid": pid}

def _serve_health(monkeypatch, by_port):
    """_get returns by_port[port] (a dict) or raises like a closed port."""
    def fake_get(path, timeout=5, port=None):
        port = port or n3memory._current_port()
        h = by_port.get(port) if isinstance(by_port, dict) else by_port(port)
        if h is None:
            raise urllib.error.URLError("refused")
        return h
    monkeypatch.setattr(n3memory, "_get", fake_get)

class FakeProc:
    def __init__(self, pid=50001, rc=None):
        self.pid = pid
        self.rc = rc

    def poll(self):
        return self.rc

def _client(port=TEST_PORT):
    return TestClient(n3memory.app, base_url=f"http://127.0.0.1:{port}")


class TestServerApi:
    ENDPOINTS = (
        ("GET", "/health"), ("POST", "/buffer"), ("POST", "/search"), ("POST", "/repair"),
        ("GET", "/list"), ("POST", "/shutdown"), ("DELETE", "/delete/example"),
        ("POST", "/gc"), ("POST", "/import"),
    )

    @pytest.mark.parametrize("headers", [
        {"Host": "evil.example"}, {"Origin": "http://evil.example"}, {"Origin": "null"},
    ])
    def test_nonlocal_host_or_any_origin_is_rejected(self, headers):
        with _client() as client:
            for method, path in self.ENDPOINTS:
                response = client.request(method, path, headers=headers)
                assert response.status_code == 403 and response.json() == {"detail": "Forbidden"}, path
            for host in (f"127.0.0.1:{TEST_PORT}", f"localhost:{TEST_PORT}"):
                assert client.get("/health", headers={"Host": host}).status_code == 200

    def test_database_endpoints_are_synchronous(self):
        for handler in (n3memory.api_buffer, n3memory.api_search, n3memory.api_repair, n3memory.api_list):
            assert not inspect.iscoroutinefunction(handler)

    def test_hook_sends_repair_limit(self, monkeypatch):
        sent = []
        def post(path, body, **kwargs):
            sent.append((path, body))
            return {"status": "ok", "results": []}
        monkeypatch.setattr(n3memory, "ensure_server", lambda cfg: True)
        monkeypatch.setattr(n3memory, "_post", post)
        _stdin(monkeypatch, {"session_id": "s", "turn_id": "t", "prompt": "test query"})
        assert n3memory.main(["--hook-submit"]) == 0
        assert sent[0] == ("/repair", {"max_records": 20})

    def test_both_http_methods_bypass_proxy_and_omit_origin(self, monkeypatch):
        received = []

        class ServerHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.command, self.path, {key.lower() for key in self.headers}))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            do_POST = do_GET

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), ServerHandler) as server:
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), ServerHandler) as proxy:
                proxy_url = f"http://127.0.0.1:{proxy.server_port}"
                for var in ("HTTP_PROXY", "http_proxy"):
                    monkeypatch.setenv(var, proxy_url)
                for var in ("NO_PROXY", "no_proxy"):
                    monkeypatch.delenv(var, raising=False)
                threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (server, proxy)]
                for thread in threads:
                    thread.start()
                try:
                    assert REAL_HTTP["_get"]("/health", port=server.server_port) == {"status": "ok"}
                    assert REAL_HTTP["_post"]("/buffer", {}, port=server.server_port) == {"status": "ok"}
                finally:
                    server.shutdown()
                    proxy.shutdown()
                    for thread in threads:
                        thread.join(timeout=5)
        assert [(method, path) for method, path, _ in received] == [("GET", "/health"), ("POST", "/buffer")]
        assert all("origin" not in headers for _, _, headers in received)

    def test_repair_endpoint_respects_limit_of_200(self, conn, fake_model):
        assert n3memory.api_repair()["count"] == 0
        for i in range(203):
            add(conn, f"unindexed record {i}")
        assert n3memory.api_repair(n3memory.RepairRequest(max_records=200))["count"] == 200
        assert conn.execute("SELECT COUNT(*) FROM memories_vec").fetchone()[0] == 200
        assert n3memory.api_repair(n3memory.RepairRequest(max_records=200))["count"] == 3


class TestRepairLocking:
    @pytest.mark.parametrize("column,new_value", [("content", "updated content"), ("id", "different-id")])
    def test_repair_skips_row_if_only_one_identity_field_changes(self, conn, cfg, monkeypatch, column, new_value):
        n3memory.run_repair(conn, cfg)
        rowid = add(conn, "original content")

        def edit_during_embedding(content):
            assert content == "original content"
            conn.execute(f"UPDATE memories SET {column} = ? WHERE rowid = ?", (new_value, rowid))
            conn.commit()
            return basis(0)

        monkeypatch.setattr(n3memory, "embed_passage", edit_during_embedding)
        assert n3memory.api_repair(n3memory.RepairRequest(max_records=1))["count"] == 0
        assert conn.execute("SELECT rowid FROM memories_vec").fetchall() == []
        assert conn.execute(f"SELECT {column} FROM memories WHERE rowid = ?", (rowid,)).fetchone() == (new_value,)

    def test_other_writer_and_repair_can_proceed_while_embedding_is_delayed(self, conn, cfg, monkeypatch):
        assert database.BUSY_TIMEOUT_SECONDS == 10
        n3memory.run_repair(conn, cfg)
        rowid = add(conn, "record awaiting embedding")
        embedding_started = threading.Event()
        release_embedding = threading.Event()
        original_embed = fake_embed("record awaiting embedding")

        def embed(content):
            if threading.current_thread().name.startswith("first-repair"):
                embedding_started.set()
                if not release_embedding.wait(timeout=5):
                    pytest.fail("repair test did not release the embedder")
            return original_embed

        monkeypatch.setattr(n3memory, "embed_passage", embed)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="first-repair") as pool:
            first = pool.submit(n3memory.api_repair, None)
            try:
                assert embedding_started.wait(timeout=5)
                conn.execute("PRAGMA busy_timeout=500")
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
                assert n3memory.api_repair()["count"] == 1
            finally:
                release_embedding.set()
            assert first.result(timeout=5) == {"status": "ok", "count": 0}
        assert conn.execute("SELECT rowid FROM memories_vec").fetchall() == [(rowid,)]


class TestNoSimilarityDedup:
    def test_only_exact_duplicates_are_skipped_with_turn_scope(self, conn, fake_model):
        def save(content, turn_id):
            return n3memory.api_buffer(n3memory.BufferRequest(content=content, turn_id=turn_id))
        for text in ("first highly similar record", "second highly similar record"):
            fake_model.mapping[text] = vec_with_cos(0.99)
            assert save(text, "t")["status"] == "ok"
        assert save("first highly similar record", "t")["reason"] == "exact_duplicate"
        assert save("first highly similar record", "u")["status"] == "ok"
        assert save("first highly similar record", None)["reason"] == "exact_duplicate"
        assert count_memories(conn) == 3


class TestVectorFilter:
    @pytest.mark.parametrize("force_fallback", [False, True])
    def test_since_includes_rows_outside_the_global_knn(self, conn, force_fallback):
        for i in range(5):
            add(conn, f"old {i}", basis(0), ts=ts_days_ago(100))
        add(conn, "recent", vec_with_cos(0.9), ts=ts_days_ago(1))
        assert "recent" not in [row["content"] for row in search_vector(conn, basis(0), 3)]
        queries = []

        class ConnectionWithoutFilteredKnn:
            def execute(self, sql, params=()):
                queries.append(sql)
                if "rowid IN" in sql and "embedding MATCH" in sql:
                    raise sqlite3.OperationalError("filtered KNN unsupported")
                return conn.execute(sql, params)

        connection = ConnectionWithoutFilteredKnn() if force_fallback else conn
        hits = search_vector(connection, basis(0), 3, since=ts_days_ago(10))
        assert [hit["content"] for hit in hits] == ["recent"]
        if force_fallback:
            assert any("vec_distance_l2" in sql for sql in queries)


class TestCjkSearch:
    def test_hiragana_grams_are_dropped_and_japanese_query_matches(self, conn):
        assert not database.fts_terms("あいうえお")
        add(conn, "架空列車の時刻表は明日から使えます")
        hits = search_fts(conn, "架空列車の時刻表を調べる")
        assert [hit["content"] for hit in hits] == ["架空列車の時刻表は明日から使えます"]

    @pytest.mark.parametrize("query", ["記憶", "PR"])
    def test_two_character_terms_find_the_bigram_row_in_hybrid_search(self, conn, query):
        assert database.bigram_text("N3MCの設定") == "N3MC の設 設定"
        row = add(conn, "記憶と PR の設定")
        assert not search_fts(conn, query)
        assert [r["rowid"] for r in database.search_fts_bigram(conn, query)] == [row]
        assert [r["content"] for r in hybrid_search(conn, query, cfg=_cfg())["results"]] == ["記憶と PR の設定"]

    def test_trigram_results_survive_bigram_error(self, conn, monkeypatch):
        add(conn, "telescope in the observatory")
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("bigram index unavailable")
        monkeypatch.setattr(processor, "search_fts_bigram", broken)
        assert [r["content"] for r in hybrid_search(conn, "telescope", cfg=_cfg())["results"]] == [
            "telescope in the observatory",
        ]


class TestSaveFailedNotice:
    @pytest.mark.parametrize("status", ["ok", "skipped"])
    def test_direct_save_failure_sets_notice_and_later_server_save_clears_it(self, monkeypatch, cfg, status):
        def locked(*args):
            raise sqlite3.OperationalError("test database is locked")
        monkeypatch.setattr(n3memory, "_connect_checked", locked)
        assert n3memory._save_record("direct record", cfg, False) == ("error", None)
        assert "save_failed" in _notices()
        monkeypatch.setattr(n3memory, "_post", lambda *args, **kwargs: {
            "status": status, "count": 1 if status == "ok" else 0,
        })
        assert n3memory._save_record("server record", cfg, True) == (status, None)
        assert "save_failed" not in _notices()


class TestModelRetry:
    def test_failed_load_is_not_retried_for_60_seconds(self, monkeypatch):
        attempted = []
        def fail(name):
            attempted.append(name)
            raise OSError("test load failure")
        clocks = iter((100.0, 159.99, 160.0, 160.0))
        monkeypatch.setattr(processor, "time", SimpleNamespace(monotonic=lambda: next(clocks)))
        monkeypatch.setattr(processor, "_load_model", fail)
        with pytest.raises(OSError):
            processor.get_model()
        with pytest.raises(RuntimeError):
            processor.get_model()
        assert len(attempted) == 1
        with pytest.raises(OSError):
            processor.get_model()
        assert len(attempted) == 2

    def test_environment_model_is_ignored(self, monkeypatch):
        monkeypatch.setenv("N3MC_EMBED_MODEL", "test/other-model")
        cfg = n3memory._load_config()
        assert cfg["embed_model"] == processor._configured_model == "intfloat/multilingual-e5-base"

    def test_failed_model_does_not_delay_switch_to_another_model(self, monkeypatch):
        monkeypatch.setattr(processor, "_model", None)
        monkeypatch.setattr(processor, "_model_name", None)
        monkeypatch.setattr(processor, "_model_failures", {})
        available = object()

        def load(name):
            if name == "unavailable/model":
                raise OSError("offline")
            return available

        monkeypatch.setattr(processor, "_load_model", load)
        with pytest.raises(OSError):
            processor.get_model("unavailable/model")
        assert processor.get_model("cached/model") is available
        with pytest.raises(RuntimeError, match="unavailable"):
            processor.get_model("unavailable/model")


class TestPackaging:
    def test_psutil_is_a_declared_dependency(self):
        project = Path(n3memorycore_free_codex.__file__).parents[1] / "pyproject.toml"
        deps = re.search(r"^dependencies\s*=\s*\[(.*?)\]", project.read_text(encoding="utf-8"), re.M | re.S)
        assert deps and re.search(r'"psutil(?:[<>=!~][^"]*)?"', deps[1])


class TestForeignServer:
    def test_port_conflict_saves_locally_and_disables_search_and_repair(self, monkeypatch, isolate, capsys):
        foreign = isolate["tmp"] / "foreign"
        _serve_health(monkeypatch, {TEST_PORT: {"root": str(foreign), "status": "ok"}})
        def unexpected(*args, **kwargs):
            pytest.fail("the foreign server must receive no command")
        monkeypatch.setattr(n3memory, "_post", unexpected)
        monkeypatch.setattr(n3memory, "_spawn", unexpected)
        assert n3memory.cmd_buffer("direct record") == 0
        assert _contents() == ["direct record"]
        assert n3memory.cmd_search("example") == 0
        assert "memory search unavailable" in capsys.readouterr().out
        assert n3memory.cmd_repair() == 0
        assert "skipped" in capsys.readouterr().err
        assert "port_conflict" in _notices()


def test_failed_supplementary_lookup_keeps_ranked_results_and_other_pairs(conn, monkeypatch):
    add(conn, "[user] shared topic one", turn_id="unavailable")
    add(conn, "[user] shared topic two", turn_id="available")
    lookup = processor.get_memories_by_turn_id

    def fail_one(db, turn):
        if turn == "unavailable":
            raise sqlite3.OperationalError("supplementary lookup failed")
        return lookup(db, turn)

    monkeypatch.setattr(processor, "get_memories_by_turn_id", fail_one)
    data = hybrid_search(conn, "shared topic", _cfg())
    assert {row["turn_id"] for row in data["results"]} == {"available", "unavailable"}
    assert set(data["pairs"]) == {"available"}
    assert data["pairs_incomplete"] is True
    assert "Supplementary exchanges could not be displayed in full" in render_memory_context("query", data)


class TestSearchImprovements:
    """Search configuration and ranking behavior shared with Free."""

    def _imp(self, **kw):
        c = dict(n3memory.DEFAULT_CONFIG)
        c.update(kw)
        return c

    def test_defaults(self):
        d = n3memory.DEFAULT_CONFIG
        assert d["vector_min_cos"] == 0.82 and d["fts_stopwords"] is True and d["kw_only_min_terms"] == 3
        assert d["top_matches_max"] == 5 and d["cross_lang_min_cos"] == 0.80
        assert d["semantic_rescue_min_cos"] == 0.80 and d["semantic_rescue_margin"] == 0.02

    def test_stopwords_dropped_from_terms(self):
        assert database.fts_terms("Who is the CEO of the company?", True) == ["CEO", "company"]
        assert "the" in database.fts_terms("Who is the CEO of the company?", False)
        assert database.fts_terms("who is the", True) == ["who", "the"]  # only function words: kept
        assert database.fts_terms("東京タワーの高さ", True) == database.fts_terms("東京タワーの高さ", False)

    def test_function_words_alone_do_not_match(self, conn):
        add(conn, "[claude] The release is on Friday and the notes are in the wiki.")
        c = self._imp(min_results=0)
        q = "Who is the CEO of the company?"
        assert hybrid_search(conn, q, c, embed_fn=lambda t: basis(5))["results"] == []
        off = dict(c, fts_stopwords=False, kw_only_min_terms=0)
        assert hybrid_search(conn, q, off, embed_fn=lambda t: basis(5))["results"]

    def test_keyword_only_rows_need_enough_terms(self, conn):
        add(conn, "[claude] zebra crossing near the park")
        add(conn, "[claude] zebra crossing station lights timing")
        c = self._imp(relative_min_score_ratio=0, min_score=0)
        q = "zebra crossing station lights"
        r = hybrid_search(conn, q, c, embed_fn=lambda t: basis(5))["results"]
        assert [x["content"] for x in r if not x["weak"]] == ["[claude] zebra crossing station lights timing"]
        assert any(x["weak"] and "near the park" in x["content"] for x in r)
        off = hybrid_search(conn, q, dict(c, kw_only_min_terms=0), embed_fn=lambda t: basis(5))["results"]
        assert len([x for x in off if not x["weak"]]) == 2

    def test_short_question_keyword_rows_reach_top_matches(self, conn):
        # a question of 1-2 terms: a row holding all of them is a Top match (kw_only_min_terms 3
        # alone could never be met)
        add(conn, "[claude] Abraham Lincoln was the 16th president.", turn_id="T1")
        add(conn, "[user] who was the 16th president?", turn_id="T1")
        add(conn, "[claude] Lincoln Park is in Chicago, Abraham.", turn_id="T2")
        add(conn, "[claude] The temperature of Alpha-9 is 21 degrees.", turn_id="T3")
        c = self._imp(min_results=0, relative_min_score_ratio=0, min_score=0)
        e5 = lambda t: basis(5)  # noqa: E731
        for q in ("Lincoln", "Abraham Lincoln"):
            d = hybrid_search(conn, q, c, embed_fn=e5)
            strong = [x["content"] for x in d["results"] if not x["weak"]]
            assert "[claude] Abraham Lincoln was the 16th president." in strong, q
            assert "T1" in d["pairs"], q
        d = hybrid_search(conn, "Alpha-9 temperature", c, embed_fn=e5)
        assert [x["content"] for x in d["results"] if not x["weak"]] ==             ["[claude] The temperature of Alpha-9 is 21 degrees."]
        # two terms: a row holding only one of them stays out of Top matches
        add(conn, "[claude] Abraham wrote a letter.", turn_id="T4")
        d = hybrid_search(conn, "Abraham Lincoln", c, embed_fn=e5)
        assert "[claude] Abraham wrote a letter." not in [x["content"] for x in d["results"] if not x["weak"]]

    def test_n3mc_words_are_not_counted_as_question_terms(self):
        terms = (database.fts_terms("Claude Code settings", True), database.bigram_terms("Claude Code settings", True))
        plain = processor._matched_terms("[user] The printer settings were reset yesterday.", terms)
        marked = processor._matched_terms("[claude 1/3] The printer settings were reset. [code omitted]", terms)
        assert plain == marked == 1

    def test_top_matches_max_caps_strong_rows_only(self, conn):
        for i in range(8):
            add(conn, f"[claude] record {i}", vec_with_cos(0.95, other=1 + i))
        r = hybrid_search(conn, "anything", self._imp(top_matches_max=3), embed_fn=lambda t: basis(0))["results"]
        assert len([x for x in r if not x["weak"]]) == 3
        r = hybrid_search(conn, "anything", self._imp(top_matches_max=0), embed_fn=lambda t: basis(0))["results"]
        assert len([x for x in r if not x["weak"]]) == 8

    def test_is_cjk_text(self):
        assert processor._is_cjk_text("[claude 1/2] ログの保存期間は 3 年です")
        assert not processor._is_cjk_text("[user] How long are logs kept?")
        assert not processor._is_cjk_text("The file 設定.json was renamed to config.json in the repository")
        assert not processor._is_cjk_text("")

    def test_best_other_language_row_is_rescued(self, conn):
        add(conn, "[claude] The backup runs at 03:30 every night.", vec_with_cos(0.81, other=1))
        add(conn, "[claude] The staging host moved last week.", vec_with_cos(0.80, other=2))
        add(conn, "[claude] ログは 3 年残します。", vec_with_cos(0.81, other=3))
        c = self._imp(min_results=0)
        q = "バックアップは何時に動く？"
        e0 = lambda t: basis(0)  # noqa: E731
        got = [x["content"] for x in hybrid_search(conn, q, c, embed_fn=e0)["results"]]
        assert got == ["[claude] The backup runs at 03:30 every night."]  # only the best, only the other script
        assert hybrid_search(conn, q, dict(c, cross_lang_min_cos=0), embed_fn=e0)["results"] == []
        assert hybrid_search(conn, q, dict(c, cross_lang_min_cos=0.82), embed_fn=e0)["results"] == []

    def test_clear_leader_below_the_floor_is_rescued(self, conn):
        e0 = lambda t: basis(0)  # noqa: E731
        add(conn, "[claude] the answer", vec_with_cos(0.815, other=1), turn_id="T1")
        add(conn, "[claude] something else", vec_with_cos(0.79, other=2), turn_id="T2")
        c = self._imp(min_results=0)
        got = [x["content"] for x in hybrid_search(conn, "q", c, embed_fn=e0)["results"]]
        assert got == ["[claude] the answer"]
        assert hybrid_search(conn, "q", dict(c, semantic_rescue_min_cos=0), embed_fn=e0)["results"] == []

    def test_no_rescue_when_the_nearest_lie_close_together(self, conn):
        e0 = lambda t: basis(0)  # noqa: E731
        add(conn, "[claude] one", vec_with_cos(0.815, other=1), turn_id="T1")
        add(conn, "[claude] two", vec_with_cos(0.805, other=2), turn_id="T2")
        add(conn, "[user] same turn as one", vec_with_cos(0.81, other=3), turn_id="T1")
        assert hybrid_search(conn, "q", self._imp(min_results=0), embed_fn=e0)["results"] == []

    def test_new_keys_are_type_checked(self, isolate):
        n3memory._load_config()
        with open(n3memory.CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.update({"fts_stopwords": "yes", "kw_only_min_terms": -1, "top_matches_max": 2.5,
                    "cross_lang_min_cos": 1.5})
        with open(n3memory.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        out = n3memory._load_config()
        assert out["fts_stopwords"] is True and out["kw_only_min_terms"] == 3
        assert out["top_matches_max"] == 5 and out["cross_lang_min_cos"] == 0.80
