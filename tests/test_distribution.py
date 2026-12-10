"""Build and exercise the generated package outside its source checkout."""

import configparser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

import n3memorycore_free_codex


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    directory = tmp_path_factory.mktemp("dist")
    source = directory / "source"
    source.mkdir()
    repo = Path(n3memorycore_free_codex.__file__).resolve().parent.parent
    for file in ("pyproject.toml", "README.md", "LICENSE", "NOTICE", "MANIFEST.in"):
        shutil.copyfile(repo / file, source / file)
    shutil.copytree(repo / "n3memorycore_free_codex", source / "n3memorycore_free_codex",
                    ignore=shutil.ignore_patterns("__pycache__"))
    wheel_dir = directory / "wheels"
    wheel_dir.mkdir()
    build_env = dict(os.environ, TEMP=str(directory), TMP=str(directory), TMPDIR=str(directory),
                     PIP_DISABLE_PIP_VERSION_CHECK="1")
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-build-isolation", "--no-index", "--no-deps",
                    "--wheel-dir", str(wheel_dir), "."], cwd=source, env=build_env, check=True, timeout=90)
    wheel, = wheel_dir.glob("*.whl")
    environment = directory / "env"
    subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", str(environment)],
                   check=True, timeout=30)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--ignore-installed", str(wheel)],
                   cwd=directory, env=build_env, check=True, timeout=60)
    return python, wheel


def test_wheel_contains_only_generated_package_and_documented_entrypoints(installed):
    _, wheel = installed
    assert wheel.name.startswith("n3memorycore_free_codex-1.10.1-")
    with zipfile.ZipFile(wheel) as bundle:
        packages = {name.partition("/")[0] for name in bundle.namelist() if ".dist-info/" not in name}
        assert packages == {"n3memorycore_free_codex"}
        entries, = [name for name in bundle.namelist() if name.endswith("/entry_points.txt")]
        config = configparser.ConfigParser()
        config.read_string(bundle.read(entries).decode("utf-8"))
        assert dict(config["console_scripts"]) == {
            "n3mc-free-codex": "n3memorycore_free_codex.n3memory:main",
            "n3mc-free-codex-hook": "n3memorycore_free_codex.codex_entry:prompt_main",
            "n3mc-free-codex-stop-hook": "n3memorycore_free_codex.codex_entry:stop_main",
        }
        assert any(name.endswith("/licenses/LICENSE") for name in bundle.namelist())
        assert any(name.endswith("/licenses/NOTICE") for name in bundle.namelist())


def test_cli_does_not_import_shadow_modules_from_caller(installed, tmp_path):
    python, _ = installed
    for name in ("argparse", "shlex", "queue", "fastapi", "pydantic", "sqlite_vec", "numpy", "uvicorn"):
        (tmp_path / f"{name}.py").write_text("raise RuntimeError('unexpected caller import')\n", encoding="utf-8")
    result = subprocess.run([str(python), "-m", "n3memorycore_free_codex.n3memory", "--help"], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert "--show-turn" in result.stdout
