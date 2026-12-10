"""Common isolation and deterministic vectors for the generated tests."""

from contextlib import closing
from pathlib import Path
import hashlib
import math
import os
import re

import pytest
from fastapi.testclient import TestClient

from n3memorycore_free_codex import n3memory, paths, state, store, transport
from n3memorycore_free_codex.core import database, processor

CACHE = os.environ.get("HF_HOME") or str(Path.home() / ".cache" / "huggingface")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    root = tmp_path / "memory-home"
    memory = root / ".memory"
    memory.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("N3MC_FREE_CODEX_HOME", str(root))
    monkeypatch.setenv("N3MC_CODEX_HOOKS_PATH", str(home / "hooks.json"))
    monkeypatch.setenv("HF_HOME", CACHE)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.delenv("N3MC_FREE_CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("N3MC_FREE_CODEX_RESERVED_PID", raising=False)
    for key, value in {
        "HOME_DIR": root, "MEMORY_DIR": memory, "CONFIG_FILE": root / "config.json",
        "DB_PATH": memory / "n3memory.db", "PID_FILE": memory / "n3mc.pid",
        "AUDIT_LOG": memory / "audit.log", "NOTICES_FILE": memory / "notices.json",
        "SERVER_LOG": memory / "server.log", "SERVER_START_FAILED": memory / "server_start_failed",
    }.items():
        monkeypatch.setattr(paths, key, value)
    monkeypatch.setattr(store, "_quick_checked", False)
    monkeypatch.setattr(n3memory.app.state, "_state", {})

    def blocked(*args, **kwargs):
        pytest.fail("unit tests must not contact a running server or start a subprocess server")

    monkeypatch.setattr(transport, "request", blocked)
    monkeypatch.setattr(transport, "_launch", blocked)
    return root


def deterministic_vector(text, name=processor.MODEL_NAME):
    vector = [0.0] * 768
    for word in re.findall(r"[^\W_]+", text.casefold()):
        slot = int.from_bytes(hashlib.sha256(word.encode("utf-8")).digest()[:2], "little") % len(vector)
        vector[slot] += 1
    norm = math.sqrt(sum(value ** 2 for value in vector)) or 1
    return [value / norm for value in vector]


@pytest.fixture
def vectors(monkeypatch):
    monkeypatch.setattr(processor, "embed_query", deterministic_vector)
    monkeypatch.setattr(processor, "embed_passage", deterministic_vector)
    monkeypatch.setattr(processor, "get_model", lambda name: object())
    return deterministic_vector


@pytest.fixture
def config(isolated):
    return state.load_config()[0]


@pytest.fixture
def connection(isolated):
    with closing(database.get_connection(paths.DB_PATH)) as conn:
        database.init_db(conn)
        yield conn


@pytest.fixture
def client(vectors, config):
    with TestClient(n3memory.app, base_url=f'http://127.0.0.1:{config["server_port"]}') as test:
        yield test
