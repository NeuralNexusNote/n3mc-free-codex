"""Database durability, compatibility, indexes and concurrent deduplication."""

from contextlib import closing
import sqlite3

import pytest
from uuid_extensions import uuid7

from n3memorycore_free_codex import paths, state, store
from n3memorycore_free_codex.core import database as db


@pytest.fixture
def add(connection):
    def insert(text, *, when=None, vector=None, turn=None):
        key = str(uuid7())
        with db.write_transaction(connection):
            rowid = db.insert_memory(connection, key, text, when or state.timestamp(), "owner",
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
    assert store.save_record("after recovery", config)["status"] == "ok"
    backup, = paths.MEMORY_DIR.glob("*.bak")
    assert backup.read_bytes() == b"not SQLite"
    assert backup.with_name(backup.name + "-wal").read_bytes() == b"an old WAL"
    assert backup.with_name(backup.name + "-shm").read_bytes() == b"an old SHM"
