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

from datetime import datetime, timedelta, timezone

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
        n3memory._SERVER_STATE["cfg"] = dict(cfg)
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
    return {**n3memory.DEFAULT_CONFIG, **overrides}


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
