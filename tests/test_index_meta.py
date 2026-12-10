"""Verify persisted index rules, batch budgets and re-embedding preflight."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from n3memorycore_free_codex import n3memory, paths, state, store, transport
from n3memorycore_free_codex.core import database as db, processor


def test_fts_rule_migration_and_vector_step_share_one_row_budget(config, connection, vectors):
    for n in range(3):
        store.save_record(f"[claude] 試験記録その{n}", config)
    db.set_meta(connection, "fts_punct_cleaned", "1")
    db.set_meta(connection, "fts_text_rules", "2")
    db.set_meta(connection, "fts_bigram", "1")
    connection.execute("UPDATE memories_fts_bi SET content='old token'")
    assert store.run_repair(connection, config, 1) == 1
    assert db.get_meta(connection, "fts_text_cursor") == "1"
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 0
    assert store.run_repair(connection, config, 2) == 2
    assert db.get_meta(connection, "fts_text_rules") == "3"
    assert db.get_meta(connection, "fts_text_cursor") is None
    assert store.run_repair(connection, config, 2) == 2
    assert store.run_repair(connection, config) == 1
    assert store.run_repair(connection, config) == 0


def test_repair_reports_distinct_changed_memory_rows(config, connection, vectors):
    store.save_record("[claude] new spelling", config)
    connection.execute("UPDATE memories_fts SET content='old index'")
    assert store.run_repair(connection, config) == 1
    assert db.get_meta(connection, "fts_text_rules") == "3"
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 1


def test_repair_does_not_lock_sqlite_during_embedding(config, connection, vectors, monkeypatch):
    store.save_record("waiting for vector", config)
    for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1")):
        db.set_meta(connection, key, value)
    started, release = Event(), Event()
    def embed(text, name):
        started.set()
        assert release.wait(timeout=5)
        return vectors(text)
    def repair():
        with closing(db.get_connection(paths.DB_PATH)) as conn:
            return store.run_repair(conn, config)
    monkeypatch.setattr(processor, "embed_passage", embed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(repair)
        try:
            assert started.wait(timeout=5)
            connection.execute("PRAGMA busy_timeout=250")
            with db.write_transaction(connection):
                db.set_meta(connection, "concurrent", "yes")
        finally:
            release.set()
        assert work.result(timeout=5) == 1


def test_reembed_success_and_dimension_preflight(config, connection, vectors, monkeypatch):
    store.save_record("record before migration", config)
    monkeypatch.setattr(processor, "embed_passage", lambda *args: [1.0] * 384)
    with pytest.raises(ValueError, match="384-dimensional"):
        store.reembed(connection, config)
    assert db.get_meta(connection, "reembed_cursor") is None
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 0
    monkeypatch.setattr(processor, "embed_passage", vectors)
    assert store.reembed(connection, config) == 1
    assert db.get_meta(connection, "embed_dim") == "768"
    assert db.get_meta(connection, "reembed_cursor") is None


@pytest.mark.parametrize("stoppable", [True, False])
def test_reembed_checks_owned_server_started_on_previous_port(config, connection, vectors, monkeypatch, capsys, stoppable):
    store.save_record("record on a changed port", config)
    process = object()
    previous_port = config["server_port"] + 1
    old_server = {"root": str(paths.HOME_DIR), "pid": 361}
    stopped = []
    def health(port):
        if port == previous_port and not (stopped and stoppable):
            return old_server
        return None
    def stop(port, response):
        stopped.append((port, response))
        return stoppable
    monkeypatch.setattr(transport, "_pid", lambda: 361)
    monkeypatch.setattr(transport, "_process", lambda pid: process if pid == 361 else None)
    monkeypatch.setattr(transport, "_other_ports", lambda found, port: {previous_port} if found is process else set())
    monkeypatch.setattr(transport, "health", health)
    monkeypatch.setattr(transport, "stop_owned", stop)
    assert n3memory.main(["--reembed"]) == (0 if stoppable else 1)
    assert stopped == [(previous_port, old_server)]
    output = capsys.readouterr()
    assert ("Re-embedded 1 record(s)" in output.out) == stoppable
    assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == int(stoppable)
    if not stoppable:
        assert "could not be stopped" in output.err
        assert db.get_meta(connection, "reembed_cursor") is None


def test_recorded_server_port_survives_unavailable_socket_table(config):
    class Process:
        pid = 361

        def net_connections(self, kind):
            raise RuntimeError("socket table unavailable")

    previous_port = config["server_port"] + 1
    metadata = paths.PID_FILE.with_suffix(".port.json")
    metadata.write_bytes(state.json_bytes({"pid": 361, "port": previous_port}))
    assert transport._other_ports(Process(), config["server_port"]) == {previous_port}
    metadata.write_bytes(state.json_bytes({"pid": 999, "port": previous_port}))
    assert transport._other_ports(Process(), config["server_port"]) == set()
