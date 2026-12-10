"""Test the atomic duplicate check under simultaneous saves."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from uuid_extensions import uuid7

from n3memorycore_free_codex import state, store
from n3memorycore_free_codex.core import database as db


def test_concurrent_deduplication(config, connection):
    gate = Barrier(2)
    def save():
        gate.wait(timeout=5)
        return store.save_record("[user] concurrent write", config, turn_id="same")
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: save(), range(2)))
    assert {response["status"] for response in result} == {"ok", "skipped"}
    assert db.count_memories(connection) == 1
    assert store.save_record("[user] concurrent write", config, turn_id="different")["status"] == "ok"
    assert db.count_memories(connection) == 2
    assert store.save_record("[user] concurrent write", config)["reason"] == "exact_duplicate"


def test_same_text_is_eligible_in_two_distinct_turns(config, connection):
    assert store.save_record("yes", config, turn_id="first")["status"] == "ok"
    assert store.save_record("yes", config, turn_id="second")["status"] == "ok"
    assert db.count_memories(connection) == 2


def test_duplicate_insert_returns_none_and_closes_transaction(connection):
    def add():
        return db.insert_memory_once(connection, str(uuid7()), "same", state.timestamp(), "owner", turn_id="first")
    assert add() is not None
    assert add() is None
    assert not connection.in_transaction
    assert db.count_memories(connection) == 1
