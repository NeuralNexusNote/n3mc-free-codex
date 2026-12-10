"""Defend module entry points against accidental imports from a working folder."""

import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

from n3memorycore_free_codex import paths


@pytest.mark.parametrize("name", ["n3memory", "codex_entry"])
def test_entry_module_starts_with_the_safe_path_block(name):
    entrypoint = Path(paths.__file__).parent / f"{name}.py"
    statements = ast.parse(entrypoint.read_text(encoding="utf-8")).body
    first, second, guard = statements[1:4]
    assert isinstance(first, ast.Import) and first.names[0].name == "os"
    assert isinstance(second, ast.Import) and second.names[0].name == "sys"
    assert isinstance(guard, ast.If) and ast.unparse(guard.test) == "__name__ == '__main__'"
    assert "del _sys.path[0]" in ast.unparse(guard)


def test_a_source_checkout_run_in_place_still_works():
    repo = Path(paths.__file__).resolve().parent.parent
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run([*paths.python_cmd(), "-B", "-m", "n3memorycore_free_codex.n3memory", "--help"],
                            cwd=repo, env=env, capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert "--buffer" in result.stdout


def test_children_are_started_with_dash_P_outside_a_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    command = paths.python_cmd()
    assert command[0] == sys.executable
    if sys.flags.isolated:
        assert command[1:] == ["-I"]
    else:
        assert command[1:] == (["-P"] if sys.version_info >= (3, 11) else [])



def test_there_are_entry_modules():
    folder = Path(paths.__file__).parent
    entries = {
        p.stem for p in folder.glob("*.py")
        if any(isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"
               for node in ast.parse(p.read_text(encoding="utf-8")).body)
    }
    assert entries == {"n3memory", "codex_entry"}


@pytest.fixture
def shadowed_checkout(tmp_path):
    repo = Path(paths.__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(repo))
    for name in ("argparse", "shlex", "queue", "fastapi", "pydantic", "sqlite_vec", "numpy", "uvicorn"):
        (tmp_path / f"{name}.py").write_text(
            "from pathlib import Path\nPath('marker').touch()\nraise ImportError('unexpected module')\n",
            encoding="utf-8",
        )
    return tmp_path, env


def test_files_in_the_current_folder_do_not_run(shadowed_checkout):
    cwd, env = shadowed_checkout
    result = subprocess.run([sys.executable, "-B", "-m", "n3memorycore_free_codex.n3memory", "--help"],
                            cwd=cwd, env=env, capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
    assert not (cwd / "marker").exists()


def test_without_the_block_they_would_run(shadowed_checkout):
    cwd, env = shadowed_checkout
    result = subprocess.run([sys.executable, "-B", "-c", "import shlex"], cwd=cwd, env=env,
                            capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode != 0 and (cwd / "marker").exists()



def test_no_child_is_started_without_python_cmd():
    folder = Path(paths.__file__).parent
    launches = []
    for p in folder.rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in {"subprocess.Popen", "subprocess.run"}:
                launches.append(ast.unparse(node.args[0]))
    assert launches
    assert not any("sys.executable" in command for command in launches)
