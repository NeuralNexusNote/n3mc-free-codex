"""Layer 5: the meta table, the model-mismatch notice and --reembed. No model needed."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from n3memorycore_free_codex import n3memory
from n3memorycore_free_codex.core.database import (
    get_meta, set_meta, delete_meta, get_vector, get_connection, init_db, vec_table_dim, count_memories,
    search_fts,
)
from tests.conftest import add, fake_embed, FakeModel, use_model, basis


def _notices():
    try:
        with open(n3memory.NOTICES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except OSError:
        return {}


def _set_config(isolate, **kw):
    path = isolate["data"] / "config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(kw)
    path.write_text(json.dumps(data), encoding="utf-8")


def _to_384(conn):
    conn.execute("DROP TABLE memories_vec")
    conn.execute("CREATE VIRTUAL TABLE memories_vec USING vec0(embedding float[384])")
    for key in ("embed_model", "embed_dim", "embed_model_at"):
        delete_meta(conn, key)
    conn.commit()


class TestMetaTable:
    def test_init_db_creates_meta(self, conn):
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'meta'").fetchone()

    def test_repair_writes_meta_keys(self, conn, cfg):
        add(conn, "a record", fake_embed("a"))
        n3memory.run_repair(conn, cfg)
        assert get_meta(conn, "fts_punct_cleaned") == "1"
        assert get_meta(conn, "fts_bigram") == "1"
        assert get_meta(conn, "embed_model") == cfg["embed_model"]
        assert get_meta(conn, "embed_dim") == "768"
        assert get_meta(conn, "fts_text_rules") == "3"

    def test_old_db_next_to_marker_files_gets_bigrams(self, conn, cfg, isolate):
        for marker in ("fts_bigram_v1", "fts_punct_cleaned", "vec_model.txt"):
            (isolate["mem"] / marker).write_text("1", encoding="utf-8")
        add(conn, "復元した記録")
        conn.execute("DELETE FROM memories_fts_bi")
        conn.execute("DELETE FROM meta")
        conn.commit()
        n3memory.run_repair(conn, cfg)
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_bi").fetchone()[0] == 1

    def test_vec_model_txt_used_only_with_vectors(self, conn, cfg, isolate):
        (isolate["mem"] / "vec_model.txt").write_text("old/model", encoding="utf-8")
        add(conn, "no vector yet")
        n3memory.run_repair(conn, cfg)
        assert get_meta(conn, "embed_model") == cfg["embed_model"]
        delete_meta(conn, "embed_model")
        add(conn, "with vector", fake_embed("v"))
        n3memory.run_repair(conn, cfg)
        assert get_meta(conn, "embed_model") == "old/model"

    def test_mismatch_notice_and_clear(self, conn, cfg):
        add(conn, "x", fake_embed("x"))
        set_meta(conn, "embed_model", "some/other-model")
        n3memory.run_repair(conn, cfg)
        assert "embed_model_mismatch" in _notices()
        assert "n3mc-free-codex --reembed" in _notices()["embed_model_mismatch"]["message"]
        set_meta(conn, "embed_model", cfg["embed_model"])
        n3memory.run_repair(conn, cfg)
        assert "embed_model_mismatch" not in _notices()


class TestReembed:
    def test_reembed_384_dimension_table(self, conn, monkeypatch, isolate):
        for i in range(3):
            add(conn, f"record {i}")
        _to_384(conn)
        conn.close()
        use_model(monkeypatch, FakeModel(dim=384))
        assert n3memory.cmd_reembed() == 0
        c = get_connection(n3memory.DB_PATH)
        assert c.execute("SELECT COUNT(*) FROM memories_vec").fetchone()[0] == count_memories(c) == 3
        assert get_meta(c, "embed_dim") == "384"
        c.close()

    def test_different_dimension_refused(self, conn, monkeypatch, capsys):
        add(conn, "kept", basis(0))
        monkeypatch.setattr(n3memory, "_health", lambda port: {"root": n3memory.HOME_DIR})
        monkeypatch.setattr(n3memory, "_request_shutdown",
                            lambda port: pytest.fail("invalid model must not stop the server"))
        conn.close()
        use_model(monkeypatch, FakeModel(dim=384))
        assert n3memory.cmd_reembed() == 1
        assert "makes 384-dimensional vectors but memories_vec has 768" in capsys.readouterr().err
        c = get_connection(n3memory.DB_PATH)
        assert get_vector(c, 1)[:2] == [1.0, 0.0]
        c.close()

    @pytest.mark.parametrize("cursor", ["invalid", b"123", "2", "9223372036854775807"])
    def test_invalid_resume_metadata_leaves_server_and_index_untouched(self, conn, monkeypatch, cfg, capsys, cursor):
        add(conn, "kept", basis(0))
        set_meta(conn, "reembed_model", cfg["embed_model"])
        conn.execute("INSERT INTO meta (key,value) VALUES ('reembed_cursor',?)", (cursor,))
        conn.commit()
        monkeypatch.setattr(n3memory, "_health", lambda port: {"root": n3memory.HOME_DIR})
        monkeypatch.setattr(n3memory, "_request_shutdown",
                            lambda port: pytest.fail("invalid resume metadata must not stop the server"))
        use_model(monkeypatch, FakeModel())
        assert n3memory.cmd_reembed() == 1
        assert "invalid resume metadata" in capsys.readouterr().err
        assert get_meta(conn, "reembed_cursor") == cursor
        assert get_vector(conn, 1)[:2] == [1.0, 0.0]

    @pytest.mark.parametrize("shutdown_ok", [True, False])
    def test_reembed_stops_own_server_on_previous_port_and_ignores_foreign_server(
            self, conn, cfg, monkeypatch, capsys, shutdown_ok):
        add(conn, "keep original until the old server stops", basis(0))
        port = cfg["server_port"]
        old_port = port + 1
        health = {port: {"root": "foreign"}, old_port: {"root": n3memory.HOME_DIR}}
        requests = []
        monkeypatch.setattr(n3memory, "_read_pid_file", lambda: (True, 123, 0))
        monkeypatch.setattr(n3memory, "_listening_ports", lambda pid: {old_port})
        monkeypatch.setattr(n3memory, "_health", lambda p: health.get(p))

        def shutdown(p):
            requests.append(p)
            if shutdown_ok:
                health.pop(p)
            return shutdown_ok

        monkeypatch.setattr(n3memory, "_request_shutdown", shutdown)
        use_model(monkeypatch, FakeModel())
        assert n3memory.cmd_reembed() == (0 if shutdown_ok else 1)
        assert requests == [old_port] and port in health
        captured = capsys.readouterr()
        if shutdown_ok:
            assert "Re-embedded 1 record" in captured.out
            assert get_vector(conn, 1)[:2] != [1.0, 0.0]
        else:
            assert "could not be stopped" in captured.err and captured.out == ""
            assert get_vector(conn, 1)[:2] == [1.0, 0.0]
            assert get_meta(conn, "reembed_cursor") is None

    def test_reembed_replaces_vectors_with_the_configured_model(self, conn, monkeypatch, isolate, cfg, capsys):
        for i in range(3):
            add(conn, f"record {i}", basis(0))
        set_meta(conn, "embed_model", "old/model")
        n3memory._notify("embed_model_mismatch", "mismatch")
        conn.close()
        _set_config(isolate, embed_model="new/model")
        model = use_model(monkeypatch, FakeModel())
        assert n3memory.cmd_reembed() == 0
        c = get_connection(n3memory.DB_PATH)
        for rowid in (1, 2, 3):
            content = c.execute("SELECT content FROM memories WHERE rowid = ?", (rowid,)).fetchone()[0]
            assert get_vector(c, rowid) == pytest.approx(fake_embed("passage: " + content), abs=1e-6)
        assert get_meta(c, "embed_model") == "new/model"
        assert get_meta(c, "reembed_cursor") is None and get_meta(c, "reembed_model") is None
        c.close()
        assert "embed_model_mismatch" not in _notices()
        assert "Re-embedded 3 record(s) with new/model." in capsys.readouterr().out
        assert len(model.calls) == 4  # the probe + 3 records

    def test_reembed_resumes_from_cursor(self, conn, monkeypatch, cfg):
        for i in range(4):
            add(conn, f"record {i}", basis(0))
        set_meta(conn, "reembed_model", cfg["embed_model"])
        set_meta(conn, "reembed_cursor", 2)
        conn.close()
        model = use_model(monkeypatch, FakeModel())
        assert n3memory.cmd_reembed() == 0
        c = get_connection(n3memory.DB_PATH)
        assert get_vector(c, 1)[:2] == [1.0, 0.0] and get_vector(c, 2)[:2] == [1.0, 0.0]
        assert get_vector(c, 3)[:2] != [1.0, 0.0]
        c.close()
        assert len(model.calls) == 3


class TestFtsTextRules:
    def _old_rows(self, conn):
        add(conn, "[claude] 白樺の記憶の設定です")
        add(conn, "[user] ログの調べ方")
        for rowid, content in conn.execute("SELECT rowid, content FROM memories").fetchall():
            conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (rowid,))
            conn.execute("INSERT INTO memories_fts(rowid, content) VALUES (?, ?)", (rowid, content))
        conn.commit()
        delete_meta(conn, "fts_text_rules")

    def test_rebuild_old_rows(self, conn, cfg):
        self._old_rows(conn)
        assert search_fts(conn, "claude")
        assert n3memory.run_repair(conn, cfg) >= 2
        assert search_fts(conn, "claude") == []
        assert get_meta(conn, "fts_text_rules") == "3"
        assert n3memory.run_repair(conn, cfg) == 0

    def test_max_records_continues_from_cursor(self, conn, cfg):
        n3memory.run_repair(conn, cfg)  # one-time steps done, rules written
        for i in range(5):
            add(conn, f"[claude] row {i}")
        for rowid, content in conn.execute("SELECT rowid, content FROM memories").fetchall():
            conn.execute("UPDATE memories_fts SET content = ? WHERE rowid = ?", (content, rowid))
        conn.commit()
        delete_meta(conn, "fts_text_rules")
        n3memory.run_repair(conn, cfg, max_records=2)
        assert get_meta(conn, "fts_text_cursor") == "2"
        assert get_meta(conn, "fts_text_rules") is None
        n3memory.run_repair(conn, cfg, max_records=2)
        assert get_meta(conn, "fts_text_cursor") == "4"
        n3memory.run_repair(conn, cfg, max_records=2)
        n3memory.run_repair(conn, cfg, max_records=2)
        assert get_meta(conn, "fts_text_rules") == "3"
        assert get_meta(conn, "fts_text_cursor") is None
        assert search_fts(conn, "claude") == []


class TestIterationMarkCjk:
    """々・〆・〇 are CJK: a DB already marked rules "2" is re-indexed and finds 佐々木 and 時々."""

    def _old_index(self, conn):
        add(conn, "佐々木さんに会った")
        add(conn, "時々雨が降る")
        for rowid, content in conn.execute("SELECT rowid, content FROM memories").fetchall():
            # what the rules of version 2 stored: the 々 splits the run
            conn.execute("DELETE FROM memories_fts_bi WHERE rowid = ?", (rowid,))
            conn.execute("INSERT INTO memories_fts_bi(rowid, content) VALUES (?, ?)", (rowid, "佐 木 さん"))
        conn.commit()
        set_meta(conn, "fts_text_rules", "2")
        set_meta(conn, "fts_bigram", "1")
        set_meta(conn, "fts_punct_cleaned", "1")

    def test_version2_db_reindexed(self, conn, cfg):
        from n3memorycore_free_codex.core.database import search_fts_bigram
        self._old_index(conn)
        assert search_fts_bigram(conn, "佐々木") == []
        assert n3memory.run_repair(conn, cfg) >= 1
        assert get_meta(conn, "fts_text_rules") == "3"
        assert search_fts_bigram(conn, "佐々木")
        assert search_fts_bigram(conn, "時々")

    def test_second_repair_changes_nothing_and_keeps_content(self, conn, cfg):
        self._old_index(conn)
        before = conn.execute("SELECT id, content FROM memories ORDER BY rowid").fetchall()
        n3memory.run_repair(conn, cfg)
        assert n3memory.run_repair(conn, cfg) == 0
        assert conn.execute("SELECT id, content FROM memories ORDER BY rowid").fetchall() == before

    def test_tokenisation(self):
        from n3memorycore_free_codex.core.database import bigram_text
        assert "佐々 々木" in bigram_text("佐々木")
        assert "〇〇" in bigram_text("〇〇") or "〇 〇" not in bigram_text("〇〇")


class TestBigramRepair:
    def test_bigram_only_gap_repaired(self, conn, cfg):
        add(conn, "日本語の記録", fake_embed("a"))
        n3memory.run_repair(conn, cfg)
        conn.execute("DELETE FROM memories_fts_bi")
        conn.commit()
        assert n3memory.run_repair(conn, cfg) == 1
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_bi").fetchone()[0] == 1
        assert n3memory.run_repair(conn, cfg) == 0

    def test_bigram_migration_obeys_max_records(self, conn, cfg):
        for i in range(7):
            add(conn, f"記録{i}番", fake_embed(str(i)))
        n3memory.run_repair(conn, cfg)
        conn.execute("DELETE FROM memories_fts_bi")
        delete_meta(conn, "fts_bigram")
        conn.commit()
        total = 0
        for _ in range(10):
            before = total
            total += n3memory.run_repair(conn, cfg, max_records=3)
            assert total - before <= 3
            if get_meta(conn, "fts_bigram") == "1" and total >= 7:
                break
        assert conn.execute("SELECT COUNT(*) FROM memories_fts_bi").fetchone()[0] == 7
        assert get_meta(conn, "fts_bigram") == "1"

    def test_same_legacy_bigram_row_is_backfilled_once_by_concurrent_repairs(self, conn, cfg, monkeypatch):
        rowid = add(conn, "同時修復の試験記録", fake_embed("a"))
        n3memory.run_repair(conn, cfg)
        conn.execute("DELETE FROM memories_fts_bi WHERE rowid=?", (rowid,))
        delete_meta(conn, "fts_bigram")
        barrier = Barrier(2, timeout=5)
        bigram_text = n3memory.bigram_text

        def both_selected_the_same_row(text):
            barrier.wait()
            return bigram_text(text)

        monkeypatch.setattr(n3memory, "bigram_text", both_selected_the_same_row)

        def repair():
            with closing(get_connection(n3memory.DB_PATH)) as worker:
                return n3memory.run_repair(worker, cfg, max_records=1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(repair) for _ in range(2)]
            assert sorted(attempt.result(timeout=15) for attempt in attempts) == [0, 1]
        assert conn.execute("SELECT rowid FROM memories_fts_bi").fetchall() == [(rowid,)]
