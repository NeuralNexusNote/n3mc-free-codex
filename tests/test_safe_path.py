"""Defend module entry points against accidental imports from a working folder."""

import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

from n3memorycore_free_codex import paths


@pytest.mark.parametrize("name", ["n3memory", "codex_entry"])
def test_bootstrap_discards_an_unrelated_working_directory_before_other_imports(name):
    entrypoint = Path(paths.__file__).parent / f"{name}.py"
    statements = ast.parse(entrypoint.read_text(encoding="utf-8")).body
    first, second, guard = statements[1:4]
    assert isinstance(first, ast.Import) and first.names[0].name == "os"
    assert isinstance(second, ast.Import) and second.names[0].name == "sys"
    assert isinstance(guard, ast.If) and ast.unparse(guard.test) == "__name__ == '__main__'"
    assert "del _sys.path[0]" in ast.unparse(guard)


def test_in_place_checkout_can_run_without_pythonpath():
    repo = Path(paths.__file__).resolve().parent.parent
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run([*paths.python_cmd(), "-B", "-m", "n3memorycore_free_codex.n3memory", "--help"],
                            cwd=repo, env=env, capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert "--buffer" in result.stdout


def test_child_python_uses_safe_path_outside_the_source_tree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    command = paths.python_cmd()
    assert command[0] == sys.executable
    if sys.flags.isolated:
        assert command[1:] == ["-I"]
    else:
        assert command[1:] == (["-P"] if sys.version_info >= (3, 11) else [])
