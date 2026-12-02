"""Exercise the CLI entry points from outside and inside the package checkout."""
import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import n3memorycore_free_codex
from n3memorycore_free_codex.paths import python_cmd


PACKAGE = Path(n3memorycore_free_codex.__file__).parent
ROOT = PACKAGE.parent
ENTRY_MODULES = ("n3memory.py", "codex_entry.py")
SHADOW_NAMES = ("argparse", "shlex", "queue", "fastapi", "pydantic", "sqlite_vec", "numpy", "uvicorn")


def test_there_are_entry_modules():
    entries = set()
    for path in PACKAGE.rglob("*.py"):
        last = ast.parse(path.read_text(encoding="utf-8")).body[-1]
        if isinstance(last, ast.If) and ast.unparse(last.test) == "__name__ == '__main__'":
            entries.add(path.name)
    assert set(ENTRY_MODULES) <= entries


@pytest.mark.parametrize("name", ENTRY_MODULES)
def test_entry_module_starts_with_the_safe_path_block(name):
    source = (PACKAGE / name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert ast.get_docstring(tree)
    first, second, guard = tree.body[1:4]
    assert ast.unparse(first) == "import os as _os"
    assert ast.unparse(second) == "import sys as _sys"
    assert isinstance(guard, ast.If) and ast.unparse(guard.test) == "__name__ == '__main__'"
    assert any(isinstance(node, ast.Delete) and ast.unparse(node) == "del _sys.path[0]"
               for node in ast.walk(guard))


@pytest.fixture
def shadow_folder(tmp_path):
    folder = tmp_path / "shadow"
    folder.mkdir()
    for name in SHADOW_NAMES:
        (folder / f"{name}.py").write_text(
            f"open({(name + '.ran')!r}, 'w').close()\nraise ImportError('shadow module executed')\n",
            encoding="utf-8",
        )
    return folder


def _run_python(cwd, *args):
    # The autouse fixture supplies an isolated HOME, USERPROFILE and N3MC_FREE_CODEX_HOME.
    env = dict(os.environ)
    for name in ("PYTHONPATH", "PYTHONSAFEPATH"):
        env.pop(name, None)
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)


def test_files_in_the_current_folder_do_not_run(shadow_folder):
    result = _run_python(shadow_folder, "-m", "n3memorycore_free_codex.n3memory", "--help")
    assert result.returncode == 0, result.stderr
    assert "usage" in result.stdout.lower()
    assert not list(shadow_folder.glob("*.ran"))


def test_without_the_block_they_would_run(shadow_folder):
    result = _run_python(shadow_folder, "-c", "import shlex")
    assert result.returncode != 0
    assert (shadow_folder / "shlex.ran").is_file()


def test_a_source_checkout_run_in_place_still_works():
    for name in ENTRY_MODULES:
        module = f"n3memorycore_free_codex.{Path(name).stem}"
        result = _run_python(ROOT, "-m", module, "--help")
        assert result.returncode == 0, result.stderr
        assert "usage" in result.stdout.lower()


def test_children_are_started_with_dash_P_outside_a_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected = [sys.executable, "-P"] if sys.version_info >= (3, 11) else [sys.executable]
    assert python_cmd() == expected
    monkeypatch.chdir(ROOT)
    assert python_cmd() == [sys.executable]


def test_no_child_is_started_without_python_cmd():
    for path in PACKAGE.rglob("*.py"):
        assert "[sys.executable," not in path.read_text(encoding="utf-8"), path
