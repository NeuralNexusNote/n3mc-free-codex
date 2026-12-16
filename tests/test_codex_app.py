"""Requests Codex's app writes itself (the next-message suggestion, its own memory consolidation)."""

import os

import pytest

from n3memorycore_free_codex import codex_app

PREFIX = codex_app.APP_PROMPT_PREFIX


@pytest.fixture
def codex_home(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.mark.parametrize("text", [
    PREFIX + ". Suggest the next message.", "  \n" + PREFIX + " for the composer",
])
def test_prefix_is_app_generated(text):
    assert codex_app.app_generated(text, None)


@pytest.mark.parametrize("text", [
    "Why does Codex send '" + PREFIX + "'?", "this is an app-generated request", "", None,
])
def test_quoted_or_other_text_is_not_app_generated(text):
    assert not codex_app.app_generated(text, None)


def test_memory_folders_of_codex_home(codex_home):
    for folder in (codex_home / "memories", codex_home / "memories_v2", codex_home / "memories_v2" / "rollouts"):
        assert codex_app.app_generated("Update the memory summary.", str(folder))
        assert codex_app.in_memory_folder(str(folder).upper() if os.name == "nt" else str(folder))


def test_rest_of_codex_home_is_the_persons_work(codex_home, tmp_path):
    for folder in (codex_home, codex_home / "worktrees" / "a1b2" / "project", codex_home / "memories_old",
                   codex_home / "memoriesX", tmp_path / "memories", tmp_path):
        assert not codex_app.app_generated("Fix the failing test.", str(folder))
    assert not codex_app.app_generated("Fix the failing test.", "")


def test_default_home_is_dot_codex(monkeypatch, tmp_path):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert codex_app.in_memory_folder(str(tmp_path / ".codex" / "memories"))
    assert not codex_app.in_memory_folder(str(tmp_path / ".codex"))


@pytest.mark.skipif(os.name != "nt", reason="Windows path forms")
def test_windows_extended_length_forms(codex_home):
    folder = str(codex_home / "memories_v2")
    assert codex_app.in_memory_folder("\\\\?\\" + folder)
    assert codex_app.in_memory_folder("\\\\.\\" + folder)
    assert codex_app.in_memory_folder(folder.replace("\\", "/"))
    other_drive = ("D" if folder[0].upper() != "D" else "E") + folder[1:]
    assert not codex_app.in_memory_folder("\\\\?\\" + other_drive)


def test_marker_is_taken_once(tmp_path):
    assert codex_app.mark(tmp_path / "data", "session", "turn")
    assert not codex_app.take_mark(tmp_path / "data", "session", "other-turn")
    assert codex_app.stop_is_app_generated(tmp_path / "data", "session", "turn", None)
    assert not codex_app.stop_is_app_generated(tmp_path / "data", "session", "turn", None)


def test_old_markers_are_pruned(tmp_path):
    directory = tmp_path / "data"
    assert codex_app.mark(directory, "session", "old")
    old, = directory.glob(codex_app.MARKER_PREFIX + "*")
    os.utime(old, (1, 1))
    assert codex_app.mark(directory, "session", "new")
    assert len(list(directory.glob(codex_app.MARKER_PREFIX + "*"))) == 1
    assert not codex_app.take_mark(directory, "session", "old")
