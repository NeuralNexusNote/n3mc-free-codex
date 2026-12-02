"""Build and inspect the wheel without using the checkout's build directories."""
import configparser
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import n3memorycore_free_codex
from n3memorycore_free_codex import n3memory


def test_wheel_has_only_codex_package_and_commands(tmp_path, paths):
    root = Path(n3memorycore_free_codex.__file__).parent.parent
    source = tmp_path / "src"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE", "NOTICE", "MANIFEST.in"):
        shutil.copyfile(root / name, source / name)
    shutil.copytree(root / "n3memorycore_free_codex", source / "n3memorycore_free_codex",
                    ignore=shutil.ignore_patterns("__pycache__"))
    output = tmp_path / "wheel"
    command = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--disable-pip-version-check",
               "--wheel-dir", str(output)]
    env = dict(os.environ)
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = str(tmp_path)
    build = subprocess.run(command + ["--no-index", "--no-build-isolation", "."], cwd=source, env=env,
                           capture_output=True, text=True, timeout=60)
    if build.returncode != 0 and any(message in build.stderr for message in (
            "Cannot import 'setuptools.build_meta'", "No module named 'wheel'",
            "invalid command 'bdist_wheel'", "configuration error: `project.license`",
            "must not contain {'license-files'} properties")):
        # A fresh virtual environment can have neither build tool installed in its runtime.
        build = subprocess.run(command + ["."], cwd=source, env=env,
                               capture_output=True, text=True, timeout=60)
    assert build.returncode == 0, build.stdout + build.stderr
    wheel, = output.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        packages = {name.split("/")[0] for name in archive.namelist() if ".dist-info/" not in name}
        assert packages == {"n3memorycore_free_codex"}
        entries, = [name for name in archive.namelist() if name.endswith(".dist-info/entry_points.txt")]
        config = configparser.ConfigParser()
        config.read_string(archive.read(entries).decode("utf-8"))
        assert dict(config["console_scripts"]) == {
            "n3mc-free-codex": "n3memorycore_free_codex.n3memory:main",
            "n3mc-free-codex-hook": "n3memorycore_free_codex.codex_entry:prompt_main",
            "n3mc-free-codex-stop-hook": "n3memorycore_free_codex.codex_entry:stop_main",
        }
    env = dict(os.environ)
    del env["N3MC_FREE_CODEX_HOME"]
    probe = subprocess.run(
        [sys.executable, "-I", "-c", "from n3memorycore_free_codex.paths import HOME_DIR; print(HOME_DIR)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10, check=True,
    )
    assert Path(probe.stdout.strip()) == paths["home"] / ".n3mc-free-codex"
    assert n3memory.DEFAULT_CONFIG["server_port"] == 18526
