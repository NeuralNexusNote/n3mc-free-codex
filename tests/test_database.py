"""Database durability, compatibility, indexes and concurrent deduplication."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
import struct

import pytest
from uuid_extensions import uuid7

from n3memorycore_free_codex import paths, n3memory
from n3memorycore_free_codex.core import database as db


@pytest.fixture
def add(connection):
    def insert(text, *, when=None, vector=None, turn=None):
        key = str(uuid7())
        with db.write_transaction(connection):
            rowid = db.insert_memory(connection, key, text, when or paths.timestamp(), "owner",
                                     embedding=vector, turn_id=turn)
        return key, rowid
    return insert


@pytest.mark.parametrize("pragma, expected", [("synchronous", 2), ("journal_mode", "wal"),
                                              ("wal_autocheckpoint", 1000), ("busy_timeout", 10000)])
def test_connection_settings(connection, pragma, expected):
    assert connection.execute(f"PRAGMA {pragma}").fetchone()[0] == expected


def test_expected_schema_and_indexes(connection):
    assert list(connection.execute("SELECT * FROM memories").description)[0][0] == "id"
    assert [row["name"] for row in connection.execute("PRAGMA table_info(memories)")] == [
        "id", "content", "timestamp", "owner_id", "local_id", "agent_name", "session_id", "turn_id"]
    assert db.vector_dimension(connection) == 768
    assert "idx_memories_turn_id" in {row["name"] for row in connection.execute("PRAGMA index_list(memories)")}
    db.init_db(connection)
    assert db.count_memories(connection) == 0


def test_migrates_legacy_columns_and_porter_index(isolated):
    with closing(db.get_connection(paths.DB_PATH)) as conn:
        conn.execute("CREATE TABLE memories(id TEXT PRIMARY KEY, content TEXT NOT NULL, "
                     "timestamp TEXT NOT NULL, owner_id TEXT NOT NULL)")
        conn.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, tokenize='porter unicode61')")
        conn.execute("INSERT INTO memories VALUES ('old', '京都市役所', '2020-01-01T00:00:00+00:00', 'owner')")
        db.init_db(conn)
        db.init_db(conn)
        assert db.search_fts(conn, "京都市", 2)[0]["id"] == "old"
        assert db.get_all_memories(conn)[0]["turn_id"] is None
        assert db.count_memories(conn) == 1


def test_atomic_insert_and_delete(connection, add, vectors):
    key, rowid = add("[user] A vocabulary marker", vector=vectors("A vocabulary marker"))
    for table in ("memories", "memories_fts", "memories_fts_bi", "memories_vec"):
        assert connection.execute(f"SELECT rowid FROM {table}").fetchone()[0] == rowid
    assert db.delete_memory(connection, key)
    assert not db.delete_memory(connection, key)
    for table in ("memories", "memories_fts", "memories_fts_bi", "memories_vec"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_invalid_vector_rolls_back_all_tables(connection, add):
    with pytest.raises(sqlite3.Error):
        add("aborted memory", vector=[1.0])
    for table in ("memories", "memories_fts", "memories_fts_bi", "memories_vec"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_missing_vector_is_repairable(connection, add):
    key, _ = add("recognizable text")
    assert [row["id"] for row in db.find_unindexed_memories(connection)] == [key]


@pytest.mark.parametrize("query,bigram", [("佐々", True), ("時々", True), ("記憶", True),
                                          ("札幌市", False), ("PR", True), ("catalog", False)])
def test_keyword_sources(query, bigram, connection, add):
    key, _ = add("[claude] 佐々木は時々札幌市の記憶をPRし、catalogにも登録する。")
    assert db.search_fts(connection, query, 10, bigram=bigram)[0]["id"] == key


@pytest.mark.parametrize("query", ["!!", "ai", "東京", "…", "\0"])
def test_trigram_discards_empty_or_short_terms(query):
    assert db.fts_terms(query) == []


def test_terms_are_bounded_and_operator_words_are_quoted(connection, add):
    add("AND OR NOT NEAR")
    assert len(db.fts_terms(" ".join(f"item{i}" for i in range(100)))) == 40
    assert db.search_fts(connection, '(AND) OR / NOT # NEAR = "quoted"', 4)


def test_bigram_preserves_non_cjk_words_next_to_cjk():
    assert db.bigram_text("N3MCの設定 caféΚαφές") == "N3MC の設 設定 caféΚαφές"


def test_internal_words_are_not_indexed(connection, add):
    add("[claude 10/10] greeting [code omitted]")
    assert db.search_fts(connection, "claude omitted", 4) == []
    assert db.search_fts(connection, "greeting", 4)


def test_old_records_and_filtered_vector_candidates(connection, add, vectors):
    old, _ = add("best token", when="2000-01-01T00:00:00.000000+00:00", vector=vectors("best token"))
    new, _ = add("other token", when="2026-06-01T00:00:00.000000+00:00", vector=vectors("other token"))
    assert db.search_vector(connection, vectors("best token"), 1)[0]["id"] == old
    assert db.search_vector(connection, vectors("best token"), 1, since="2026-01-01")[0]["id"] == new
    assert [row["id"] for row in db.get_all_memories(connection, until="2020-01-01")] == [old]
    assert db.count_memories(connection) == 2


def test_turn_chunks_sorted_numerically(connection, add):
    for text in ("[claude 2/2] end", "[user] question", "[claude 1/2] start"):
        add(text, turn="exchange")
    assert [row["content"] for row in db.get_memories_by_turn_id(connection, "exchange")] == [
        "[user] question", "[claude 1/2] start", "[claude 2/2] end"]


def test_corrupt_db_is_quarantined_and_saved_again(config):
    paths.DB_PATH.write_bytes(b"not SQLite")
    paths.DB_PATH.with_name(paths.DB_PATH.name + "-wal").write_bytes(b"an old WAL")
    paths.DB_PATH.with_name(paths.DB_PATH.name + "-shm").write_bytes(b"an old SHM")
    assert n3memory.save_record("after recovery", config)["status"] == "ok"
    backup, = paths.MEMORY_DIR.glob("*.bak")
    assert backup.read_bytes() == b"not SQLite"
    assert backup.with_name(backup.name + "-wal").read_bytes() == b"an old WAL"
    assert backup.with_name(backup.name + "-shm").read_bytes() == b"an old SHM"


def test_corrupt_db_preserves_wal_as_it_was_before_sqlite_open(monkeypatch):
    paths.DB_PATH.write_bytes(b"not SQLite")
    wal = paths.DB_PATH.with_name(paths.DB_PATH.name + "-wal")
    wal.write_bytes(b"original WAL")
    get_connection = db.get_connection

    def overwrite_wal_on_open(path):
        if not list(paths.MEMORY_DIR.glob("*.bak")):
            wal.write_bytes(b"WAL rewritten by SQLite")
            raise sqlite3.DatabaseError("file is not a database")
        return get_connection(path)

    monkeypatch.setattr(db, "get_connection", overwrite_wal_on_open)
    n3memory.connect_checked("quick_check").close()
    backup_wal, = paths.MEMORY_DIR.glob("*.bak-wal")
    assert backup_wal.read_bytes() == b"original WAL"


@pytest.fixture
def add_indexed(add, vectors):
    def insert(text, *, when=None, embed=True, turn_id=None):
        return add(text, when=when, vector=vectors(text) if embed else None, turn=turn_id)[1]
    return insert


class TestSchema:
    def test_tables_created(self, connection):
        names = {r["name"] for r in connection.execute("SELECT name FROM sqlite_master")}
        assert {"memories", "memories_fts", "memories_fts_bi", "memories_vec", "meta"} <= names

    def test_migrate_idempotent(self, connection):
        db.migrate_schema(connection)
        db.migrate_schema(connection)

    def test_add_missing_columns(self, tmp_path):
        with closing(sqlite3.connect(tmp_path / "old.db")) as c:
            c.row_factory = sqlite3.Row
            c.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, "
                      "timestamp TEXT NOT NULL, owner_id TEXT NOT NULL)")
            db.migrate_schema(c)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(memories)")}
            assert {"local_id", "agent_name", "session_id", "turn_id"} <= cols

    def test_fts_tokenizer_is_trigram(self, connection):
        sql = connection.execute("SELECT sql FROM sqlite_master WHERE name='memories_fts'").fetchone()["sql"]
        assert "trigram" in sql and "content=" not in sql

    def test_migrate_tokenizer_to_trigram(self, tmp_path):
        with closing(db.get_connection(tmp_path / "t.db")) as c:
            db.init_db(c)
            db.insert_memory(c, str(uuid7()), "[user] 架空の惑星アルファの気温", paths.timestamp(), "owner")
            c.execute("DROP TABLE memories_fts")
            c.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content, tokenize='porter unicode61')")
            db.migrate_schema(c)
            assert "trigram" in c.execute("SELECT sql FROM sqlite_master WHERE name='memories_fts'").fetchone()["sql"]
            assert db.search_fts(c, "アルファの気温", 10)


class TestInsertAndRetrieve:
    def test_insert_count(self, connection, add_indexed):
        add_indexed("[user] hello world")
        assert db.count_memories(connection) == 1

    def test_three_table_consistency(self, connection, add_indexed):
        rowid = add_indexed("[user] hello world")
        for t in ("memories_fts", "memories_fts_bi", "memories_vec"):
            assert connection.execute(f"SELECT 1 FROM {t} WHERE rowid=?", (rowid,)).fetchone()

    def test_insert_without_embedding(self, connection, add_indexed):
        rowid = add_indexed("[user] hello", embed=False)
        assert connection.execute("SELECT 1 FROM memories_vec WHERE rowid=?", (rowid,)).fetchone() is None
        assert [r["rowid"] for r in db.find_unindexed_memories(connection)] == [rowid]

    def test_rowid_returned(self, connection, add_indexed):
        assert add_indexed("a b c") == 1 and add_indexed("d e f") == 2


class TestDelete:
    def test_delete_three_tables(self, connection, vectors):
        mid = str(uuid7())
        rowid = db.insert_memory(connection, mid, "[user] 記憶の設定", paths.timestamp(), "o", embedding=vectors("x"))
        assert db.delete_memory(connection, mid)
        for t in ("memories", "memories_fts", "memories_fts_bi", "memories_vec"):
            assert connection.execute(f"SELECT 1 FROM {t} WHERE rowid=?", (rowid,)).fetchone() is None

    def test_delete_nonexistent(self, connection):
        assert db.delete_memory(connection, "nope") is False


class TestDedup:
    def test_exact_duplicate_detected(self, connection, add_indexed):
        add_indexed("same", turn_id="t1")
        assert db.check_exact_duplicate(connection, "same", turn_id="t1")
        assert db.check_exact_duplicate(connection, "same")
        assert not db.check_exact_duplicate(connection, "same", turn_id="t2")

    def test_no_false_positive(self, connection, add_indexed):
        add_indexed("same")
        assert not db.check_exact_duplicate(connection, "same!")


class TestUnindexed:
    def test_vec_missing_detected(self, connection, add_indexed):
        add_indexed("no vector", embed=False)
        assert len(db.find_unindexed_memories(connection)) == 1

    def test_all_indexed(self, connection, add_indexed):
        add_indexed("indexed")
        assert db.find_unindexed_memories(connection) == []


class TestFTS:
    def test_punctuation_removal(self):
        assert db.strip_fts_punctuation("架空の惑星「アルファ9」の気温設定") == "架空の惑星アルファ9の気温設定"

    def test_short_query_skipped(self, connection, add_indexed):
        add_indexed("[user] AI と 東京")
        assert db.fts_terms("AI 東京") == []
        assert db.search_fts(connection, "AI 東京", 10) == []

    def test_basic_search(self, connection, add_indexed):
        add_indexed("[user] the quick brown fox jumps")
        assert db.search_fts(connection, "what does the quick fox do", 10)

    def test_punctuation_tolerance(self, connection, add_indexed):
        add_indexed("[user] 架空の惑星「アルファ9」の気温設定")
        assert db.search_fts(connection, "アルファ9の気温", 10)

    def test_max_terms_limit(self):
        q = db.fts_terms(" ".join(f"word{i:03d}" for i in range(100)))
        assert len(q) == 40


class TestVectorSearch:
    def test_vector_search_results(self, connection, add_indexed, vectors):
        add_indexed("alpha")
        add_indexed("beta")
        hits = db.search_vector(connection, vectors("alpha"), 5)
        assert hits[0]["content"] == "alpha" and hits[0]["distance"] < 1e-3

    def test_empty_db_vector_search(self, connection, vectors):
        assert db.search_vector(connection, vectors("x"), 5) == []


class TestRetentionAndRange:
    def test_old_records_retained(self, connection, add_indexed):
        old = (datetime.now(timezone.utc) - timedelta(days=4000)).isoformat()
        add_indexed("ancient", when=old)
        assert db.count_memories(connection) == 1

    def test_no_gc_decrements_count(self, connection, add_indexed):
        add_indexed("a1")
        add_indexed("a2")
        assert db.count_memories(connection) == 2

    def test_since_filter_excludes_old(self, connection, add_indexed, vectors):
        add_indexed("old record", when="2020-01-01T00:00:00+00:00")
        add_indexed("new record", when="2026-01-01T00:00:00+00:00")
        hits = db.search_vector(connection, vectors("old record"), 5, since="2025-01-01T00:00:00+00:00")
        assert [h["content"] for h in hits] == ["new record"]

    def test_until_filter_excludes_new(self, connection, add_indexed):
        add_indexed("old record", when="2020-01-01T00:00:00+00:00")
        add_indexed("new record", when="2026-01-01T00:00:00+00:00")
        assert [r["content"] for r in db.get_all_memories(connection, until="2021-01-01T00:00:00+00:00")] == ["old record"]


class TestSerialization:
    def test_roundtrip(self, vectors):
        v = vectors("x")
        back = list(struct.unpack("<768f", db.serialize_vector(v)))
        assert len(back) == 768 and abs(back[0] - v[0]) < 1e-6
