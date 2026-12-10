"""Configuration, repair cursors, CLI behavior, and ownership regressions."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from n3memorycore_free_codex import paths, state, store, transport


@pytest.mark.parametrize("key,value,expected", [
    ("server_port", 70000, 18526), ("server_port", -1, 18526), ("server_port", True, 18526),
    ("half_life_days", 0, 90), ("search_query_max_chars", 2000.0, 2000),
    ("pair_max_chars", "3000", 3000), ("min_score", 1.5, 0.2), ("min_results", -1, 3),
    ("min_results", 0, 0), ("search_result_limit", 1366, 20), ("search_result_limit", 1365, 1365),
])
def test_invalid_config_field_does_not_replace_stored_bytes(config, key, value, expected):
    before = state.json_bytes(dict(config, **{key: value}, custom="keep"))
    paths.CONFIG_FILE.write_bytes(before)
    result, raw = state.load_config()
    assert result[key] == expected and type(result[key]) is type(expected)
    assert result["custom"] == "keep" and raw == before == paths.CONFIG_FILE.read_bytes()


def test_bad_json_recovers_ids_from_existing_database(config):
    store.save_record("ID seed", config)
    paths.CONFIG_FILE.write_bytes(b"{unreadable")
    result, raw = state.load_config()
    assert result["owner_id"] == config["owner_id"] and result["local_id"] == config["local_id"]
    assert paths.CONFIG_FILE.read_bytes() == raw == b"{unreadable"
    assert "config_unreadable" in json.loads(paths.NOTICES_FILE.read_bytes())


def test_concurrent_fill_preserves_one_pair_of_ids(isolated):
    paths.CONFIG_FILE.write_bytes(b'{"customer_key": "keep"}')
    gate = Barrier(2)
    def read():
        gate.wait(timeout=5)
        config, _ = state.load_config()
        return config["owner_id"], config["local_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: read(), range(2)))
    stored = json.loads(paths.CONFIG_FILE.read_bytes())
    assert ids == [(stored["owner_id"], stored["local_id"])] * 2
    assert stored["customer_key"] == "keep"


def test_config_fingerprint_counts_code_and_ignores_json_formatting(tmp_path):
    package = tmp_path / "test_package"
    package.mkdir()
    source = package / "paths.py"
    source.write_text("root = 1", encoding="utf-8")
    a = state.compute_code_version(b'{"a": 1, "b": 2}', package)
    assert a == state.compute_code_version(b'{ "b":2,"a":1 }', package)
    assert a != state.compute_code_version(b'{"a":2,"b":2}', package)
    source.write_text("root = 2", encoding="utf-8")
    assert a != state.compute_code_version(b'{"a":1,"b":2}', package)


def test_bad_notice_timestamp_is_treated_as_unseen():
    paths.NOTICES_FILE.write_bytes(state.json_bytes({"sample": {"message": "review", "last_shown": "unknown"}}))
    assert state.take_notices() == ["review"]
    assert state.take_notices() == []
    state.clear_notice("sample")
    assert json.loads(paths.NOTICES_FILE.read_bytes()) == {}


@pytest.mark.parametrize("server,expected", [
    ("none", "none"), ("legacy", "legacy"), ("different", "foreign"),
    ("same", "ok"), ("stale", "stale"),
])
def test_health_identity(server, expected):
    own = str(paths.HOME_DIR)
    values = {"none": None, "legacy": {"status": "ok", "root": ""},
              "different": {"root": str(paths.HOME_DIR.parent)}, "same": {"root": own, "code_version": "good"},
              "stale": {"root": own, "code_version": "old"}}
    assert transport.health_decision(values[server], "good") == expected


def test_foreign_server_is_skipped_without_shutdown(config, monkeypatch):
    monkeypatch.setattr(transport, "health", lambda port: {"root": str(paths.HOME_DIR.parent)})
    target = transport.ensure_server(config, state.json_bytes(config))
    assert target.port is None and "another" in target.problem
    assert "port_conflict" in json.loads(paths.NOTICES_FILE.read_bytes())


@pytest.mark.parametrize("invalid_root", [[], None, "", "relative"])
def test_invalid_explicit_root_is_not_treated_as_a_legacy_server(config, monkeypatch, invalid_root):
    monkeypatch.setattr(transport, "health", lambda port: {"root": invalid_root, "pid": 123})
    def unexpected_stop(*args):
        pytest.fail("a malformed explicit root must not enter the legacy server stop path")
    monkeypatch.setattr(transport, "_stop_legacy", unexpected_stop)
    target = transport.ensure_server(config, state.json_bytes(config))
    assert target.port is None
    assert "port_conflict" in json.loads(paths.NOTICES_FILE.read_bytes())


def test_legacy_response_without_root_still_checks_verified_server(config, monkeypatch):
    legacy = {"status": "ok"}
    attempts = []
    monkeypatch.setattr(transport, "health", lambda port: legacy)
    def check(port, response):
        attempts.append((port, response))
        return False
    monkeypatch.setattr(transport, "_stop_legacy", check)
    assert transport.ensure_server(config, state.json_bytes(config)).port is None
    assert attempts == [(config["server_port"], legacy)]


def test_configured_target_must_have_both_valid_keys(config):
    malformed = dict(config, connect_server_port=19002, connect_server_root="relative")
    assert transport.connected_target(malformed) is None
    assert "connection_incomplete" in json.loads(paths.NOTICES_FILE.read_bytes())
    valid = dict(malformed, connect_server_root=str(paths.HOME_DIR.parent / "target"))
    assert transport.connected_target(valid).connected
    assert "connection_incomplete" not in json.loads(paths.NOTICES_FILE.read_bytes())
