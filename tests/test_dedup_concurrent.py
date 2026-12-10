"""Test the atomic duplicate check under simultaneous saves."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from uuid_extensions import uuid7

from n3memorycore_free_codex import paths, n3memory
from n3memorycore_free_codex.core import database as db


class TestDedupConcurrent:
    def test_concurrent_same_turn_saved_once(self, client):
        gate = Barrier(2)

        def save():
            gate.wait(timeout=5)
            return client.post("/buffer", json={"content": "[user] concurrent write", "turn_id": "T"}).json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: save(), range(2)))
        assert sorted(result["status"] for result in results) == ["ok", "skipped"]
        assert next(result for result in results if result["status"] == "skipped")["reason"] == "exact_duplicate"
        assert client.get("/list").json()["total"] == 1

    def test_same_text_other_turn_still_saved(self, client):
        for turn in ("first", "second"):
            assert client.post("/buffer", json={"content": "[user] same", "turn_id": turn}).json()["status"] == "ok"
        assert client.get("/list").json()["total"] == 2

    def test_insert_memory_once_returns_none_for_a_duplicate(self, connection):
        def add():
            return db.insert_memory_once(connection, str(uuid7()), "same", paths.timestamp(), "owner", turn_id="first")

        assert add() is not None
        assert add() is None
        assert not connection.in_transaction
        assert db.count_memories(connection) == 1
