"""Ranking and context assembly without loading the embedding model."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event

import pytest

from n3memorycore_free_codex import codex_install, n3memory, paths
from n3memorycore_free_codex.core import database, processor
from test_codex_hooks import offline, send


def test_later_reply_cannot_change_historical_search(config, connection, vectors):
    for turn, text in (("a", "[user] quartz"), ("b", "[user] quartz specimen")):
        n3memory.save_record(text, config, embed=True, turn_id=turn)
    connection.execute("UPDATE memories SET timestamp='2026-12-01T00:00:00+00:00'")
    for turn in ("a", "b"):
        n3memory.save_record("[claude] quartz specimen", config, embed=True, turn_id="later-" + turn)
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
        n3memory.save_record(text, config, embed=True, turn_id="quartz", session_id="s")
    result = processor.hybrid_search(connection, "quartz specimen", dict(config, vector_min_cos=0.6),
                                     "s", query_vec=vectors("quartz specimen"))
    assert len(result["results"]) == 2
    assert len(result["pairs"]["quartz"]) == 3
    output = processor.render_memory_context("quartz specimen", result)
    assert "shown above as [1]" in output
    assert output.index("## Top matches") < output.index("## Previous matching")


def test_omission_reference_connected_and_standalone(config, connection, vectors):
    n3memory.save_record("[user] orchid marker", config, embed=True, turn_id="orchid")
    result = processor.hybrid_search(connection, "orchid marker", dict(config, pair_max_chars=1))
    assert result["pairs"] == {} and result["pairs_omitted"] == {"orchid": 1}
    assert "--show-turn orchid" in processor.render_memory_context("orchid", result)
    assert "connected product CLI" in processor.render_memory_context("orchid", result, connected=True)


def test_identical_hits_preserve_rank_and_move_all_provenance_fields():
    old = {"id": "a", "timestamp": "2000", "content": "same", "score": 0.9, "filter_score": 0.7, "session_id": "old"}
    new = dict(old, id="z", timestamp="2026", score=0.3, filter_score=0.5, session_id="new")
    assert processor._collapse([old, new]) == [dict(new, score=0.9, filter_score=0.7)]


def test_search_api_keeps_ranked_hits_and_other_pairs_when_one_lookup_fails(client, config, monkeypatch):
    for content, turn_id in (("quartz specimen", "failed"), ("quartz specimen quartz specimen", "retained")):
        assert n3memory.save_record(content, config, embed=True, turn_id=turn_id)["status"] == "ok"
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


class TestHitTurnId:
    def test_hit_headings_include_turn_id_when_present(self):
        row = {"id": "strong", "timestamp": "2026-01-12T04:00:00+00:00", "score": 0.4, "content": "first"}
        data = {"results": [
            dict(row, turn_id="strong-turn"),
            dict(row, id="weak", weak=True, turn_id="weak-turn"),
            dict(row, id="manual"),
        ]}
        headings = [
            line for line in processor.render_memory_context("search", data).splitlines() if line.startswith("## [")
        ]
        assert "turn=strong-turn" in headings[0]
        assert "turn=" not in headings[1]
        assert "turn=weak-turn" in headings[2]


class TestSystemInputs:
    @pytest.mark.parametrize("prompt", [
        "<task-notification>completed</task-notification>",
        "<agent-message from=example>report</agent-message>",
        "<system-reminder>context</system-reminder>",
        "<system-reminder>missing close",
    ])
    def test_system_input_is_not_saved_or_searched(self, monkeypatch, capsys, prompt):
        monkeypatch.setattr(n3memory, "prepare", lambda: pytest.fail("system input reached recall or save"))
        assert send("UserPromptSubmit", prompt) == 0
        assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"] == "_No relevant memories found._"
        assert json.loads(paths.AUDIT_LOG.read_bytes()) == {
            "hook": "UserPromptSubmit", "stage": "skipped", "reason": "system_prompt",
        }
        assert not paths.DB_PATH.exists()

    @pytest.mark.parametrize("body", ["<agent-message is literal", "<div> is HTML"])
    def test_user_text_with_or_without_leading_reminders_is_saved(self, offline, body):
        wrapper = "<system-reminder>first</system-reminder>\n<system-reminder>second</system-reminder>\n"
        assert send("UserPromptSubmit", wrapper + body) == 0
        assert send("Stop", "A reply in the same turn.") == 0
        with n3memory.open_existing() as connection:
            rows = database.get_memories_by_turn_id(connection, "turn")
        assert [row["content"] for row in rows] == ["[user] " + body, "[claude] A reply in the same turn."]


class TestWindowsHookPaths:
    def test_windows_paths_are_replaced_by_init(self, monkeypatch):
        monkeypatch.setattr(codex_install.subprocess, "run", lambda *args, **kwargs: None)
        hook_path = codex_install.hook_path()
        commands = {
            "UserPromptSubmit": r"C:\Tools\n3mc-free-codex-hook.exe",
            "Stop": r"C:\Tools\n3mc-free-codex-stop-hook.exe",
        }
        old = {"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]
                         for event, command in commands.items()}}
        hook_path.write_bytes(paths.json_bytes(old))
        assert codex_install.register_hooks()[1]
        updated = json.loads(hook_path.read_bytes())["hooks"]
        for event, flag in codex_install.EVENTS.items():
            handlers = [handler for group in updated[event] for handler in group["hooks"]]
            assert [handler["command"] for handler in handlers] == [codex_install.handler_command(flag)]


class TestRepairLocking:
    def test_repair_does_not_lock_sqlite_during_embedding(self, config, connection, vectors, monkeypatch):
        n3memory.save_record("waiting for vector", config)
        for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1")):
            database.set_meta(connection, key, value)
        started, release = Event(), Event()
        def embed(text, name):
            started.set()
            assert release.wait(timeout=5)
            return vectors(text)
        def repair():
            with closing(database.get_connection(paths.DB_PATH)) as conn:
                return n3memory.run_repair(conn, config)
        monkeypatch.setattr(processor, "embed_passage", embed)
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(repair)
            try:
                assert started.wait(timeout=5)
                connection.execute("PRAGMA busy_timeout=250")
                with database.write_transaction(connection):
                    database.set_meta(connection, "concurrent", "yes")
            finally:
                release.set()
            assert work.result(timeout=5) == 1


    def test_two_repairs_leave_one_vector_for_the_same_row(self, config, connection, vectors, monkeypatch):
        assert database.BUSY_TIMEOUT_SECONDS == 10
        n3memory.save_record("one row to repair", config)
        for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1"), ("embed_model", config["embed_model"])):
            database.set_meta(connection, key, value)
        gate = Barrier(2)

        def embed(text, name):
            gate.wait(timeout=5)
            return vectors(text)

        def repair():
            with closing(database.get_connection(paths.DB_PATH)) as conn:
                return n3memory.run_repair(conn, config)

        monkeypatch.setattr(processor, "embed_passage", embed)
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: repair(), range(2))) == [0, 1]
        assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 1


class TestReembed:
    def test_reembed_success_and_dimension_preflight(self, config, connection, vectors, monkeypatch):
        n3memory.save_record("record before migration", config)
        monkeypatch.setattr(processor, "embed_passage", lambda *args: [1.0] * 384)
        with pytest.raises(ValueError, match="384-dimensional"):
            n3memory.reembed(connection, config)
        assert database.get_meta(connection, "reembed_cursor") is None
        assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 0
        monkeypatch.setattr(processor, "embed_passage", vectors)
        assert n3memory.reembed(connection, config) == 1
        assert database.get_meta(connection, "embed_dim") == "768"
        assert database.get_meta(connection, "reembed_cursor") is None


    def test_reembed_supports_existing_384_dimensional_table(self, config, connection, monkeypatch):
        n3memory.save_record("record before model update", config)
        connection.execute("DROP TABLE memories_vec")
        connection.execute("CREATE VIRTUAL TABLE memories_vec USING vec0(embedding float[384])")
        monkeypatch.setattr(processor, "embed_passage", lambda *args: [1.0] * 384)
        assert n3memory.reembed(connection, config) == 1
        assert database.get_meta(connection, "embed_dim") == "384"
        assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 1


class TestRecallThreadSession:
    def test_recall_cli_filters_parallel_conversations_and_uses_small_query_limit(self, config, capsys):
        for index in range(14):
            for session in ("letter", "other"):
                n3memory.save_record(f"[user] item {index}", config, session_id=session, turn_id=f"{session}{index}")
        with n3memory.open_existing() as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
            rows = n3memory._thread(conn, "letter6", 6, 5)
        assert [row["turn_id"] for row in rows] == [f"letter{i}" for i in range(12)]
        assert n3memory.main(["--recall-thread", "letter6", "--before", "0", "--after", "0", "--format", "jsonl"]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out)["turn_id"] == "letter6"
        assert output.err == "Total: 1 records\n"


class TestFtsTextRules:
    def test_fts_rule_migration_and_vector_step_share_one_row_budget(self, config, connection, vectors):
        for n in range(3):
            n3memory.save_record(f"[claude] 試験記録その{n}", config)
        database.set_meta(connection, "fts_punct_cleaned", "1")
        database.set_meta(connection, "fts_text_rules", "2")
        database.set_meta(connection, "fts_bigram", "1")
        connection.execute("UPDATE memories_fts_bi SET content='old token'")
        assert n3memory.run_repair(connection, config, 1) == 1
        assert database.get_meta(connection, "fts_text_cursor") == "1"
        assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 0
        assert n3memory.run_repair(connection, config, 2) == 2
        assert database.get_meta(connection, "fts_text_rules") == "3"
        assert database.get_meta(connection, "fts_text_cursor") is None
        assert n3memory.run_repair(connection, config, 2) == 2
        assert n3memory.run_repair(connection, config) == 1
        assert n3memory.run_repair(connection, config) == 0


class TestChunkLimit:
    @pytest.mark.parametrize("width", [1, 2, 7, 40, 400])
    def test_chunk_width_and_content(self, width):
        text = "x" * 10 + "\r\n\r\n" + "y" * 400
        chunks = processor.chunk_text(text, max_chars=width)
        assert all(0 < len(chunk) <= width and chunk.strip() for chunk in chunks)
        assert sum(chunk.count("x") for chunk in chunks) >= 10
        assert sum(chunk.count("y") for chunk in chunks) >= 400



class TestJapaneseFts:
    def test_unsegmented_japanese_and_short_terms(self, config, connection, vectors):
        n3memory.save_record("架空の惑星アルファの気温を確認します。", config, embed=True)
        assert database.search_fts(connection, "アルファの気温", 10)
        assert "してく" not in database.fts_terms("確認してください")
        for query in ("!?+*", "AI", "東京"):
            processor.hybrid_search(connection, query, config)


class TestBigramIndex:
    def test_cjk_and_short_latin_terms_are_searchable(self, config, connection, vectors):
        assert database.bigram_text("N3MCの設定") == "N3MC の設 設定"
        n3memory.save_record("記憶を保存して PR を確認する", config)
        for query in ("記憶", "PR"):
            row, = database.search_fts(connection, query, 10, bigram=True)
            assert processor.hybrid_search(connection, query, config)["results"][0]["id"] == row["id"]
        assert database.delete_memory(connection, row["id"])
        assert not database.search_fts(connection, "記憶", 10, bigram=True)


class TestReplyRerank:
    def test_reply_changes_order_only_when_enabled(self, config, connection, vectors, monkeypatch):
        monkeypatch.setattr(processor, "embed_passage", lambda text, name: vectors("survey desk" if text.startswith("[user]") else text))
        for turn, reply, date in [("answer", "the survey desk", "2026-12-01"), ("other", "separate topic", "2026-12-02")]:
            n3memory.save_record("[user] survey desk " + turn, config, embed=True, turn_id=turn)
            n3memory.save_record("[claude] " + reply, config, embed=True, turn_id=turn)
            connection.execute("UPDATE memories SET timestamp=? WHERE turn_id=?", (date, turn))
        def search(enabled):
            cfg = dict(config, reply_sim_rerank_enabled=enabled, reply_sim_floor=0.1,
                       reply_sim_alpha=0.9, version_order_enabled=False)
            return processor.hybrid_search(connection, "survey desk", cfg)["results"]

        assert config["reply_sim_rerank_enabled"] is False
        assert search(False)[0]["turn_id"] == "other"
        assert search(True)[0]["turn_id"] == "answer"


class TestRolePrefixNotIndexed:
    def test_only_actual_text_is_indexed(self, config, connection):
        for content in ("[user] primary subject", "[claude] [code omitted]", "literal [claude] mention"):
            n3memory.save_record(content, config)
        for bigram in (False, True):
            assert not database.search_fts(connection, "user", 10, bigram=bigram)
            assert not database.search_fts(connection, "code", 10, bigram=bigram)
            row, = database.search_fts(connection, "claude", 10, bigram=bigram)
            assert row["content"] == "literal [claude] mention"


class TestMetaTable:
    def test_repair_populates_index_and_model_metadata(self, config, connection, vectors):
        assert "meta" in {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        n3memory.save_record("old searchable record", config)
        n3memory.run_repair(connection, config)
        expected = {"fts_punct_cleaned": "1", "fts_bigram": "1", "embed_model": config["embed_model"], "embed_dim": "768"}
        assert expected.items() <= dict(connection.execute("SELECT key,value FROM meta")).items()


    def test_model_marker_and_mismatch_notice_follow_existing_index(self, config, connection, vectors):
        n3memory.save_record("record with an old vector", config, embed=True)
        connection.execute("DELETE FROM meta WHERE key='embed_model'")
        marker = paths.MEMORY_DIR / "vec_model.txt"
        marker.write_text("previous-model", encoding="utf-8")
        n3memory.run_repair(connection, config)
        assert database.get_meta(connection, "embed_model") == "previous-model"
        message = paths._notices()["embed_model_mismatch"]["message"]
        assert "previous-model" in message and config["embed_model"] in message
        n3memory.run_repair(connection, dict(config, embed_model="previous-model"))
        assert "embed_model_mismatch" not in paths._notices()
