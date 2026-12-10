"""Build and exercise the generated package outside its source checkout."""

import configparser
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

import pytest
import sqlite_vec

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


def test_installed_registered_hooks_save_recall_and_exclude(installed, tmp_path, isolated):
    python, _ = installed
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    (isolated / "config.json").write_text(json.dumps({"server_port": port}), encoding="utf-8")
    cli = [str(python), "-I", "-B", "-m", "n3memorycore_free_codex.n3memory"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2")
    registry = Path(env["N3MC_CODEX_HOOKS_PATH"])
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}"

    def run(command, payload=None):
        result = subprocess.run(command, cwd=tmp_path, env=env,
                                input=json.dumps(payload) if payload else None, capture_output=True,
                                text=True, encoding="utf-8", timeout=125)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def ask(event, session, turn, body):
        field = "prompt" if event == "UserPromptSubmit" else "last_assistant_message"
        payload = {"hook_event_name": event, "session_id": session, "turn_id": turn, field: body}
        command = handlers[event]
        return json.loads(run(command if os.name == "nt" else shlex.split(command), payload) or "{}")

    assert "Registered" in run([*cli, "--init"])
    document = json.loads(registry.read_bytes())["hooks"]
    handlers = {event: groups[0]["hooks"][0]["command"] for event, groups in document.items()}
    prompt, stop = "UserPromptSubmit", "Stop"
    assert set(handlers) == {prompt, stop}
    try:
        for index, (question, reply) in enumerate((
            ("In which building is the survey desk?", "The survey desk is in Juniper Hall."),
            ("What time do the practice sessions begin?", "Practice sessions begin before noon."),
            ("Which instrument did the choir purchase?", "The choir purchased a portable keyboard."),
        ), 1):
            turn = f"separate-{index}"
            context = ask(prompt, "first", turn, question)
            assert "hookSpecificOutput" in context
            assert ask(stop, "first", turn, reply) == {}
            whole = run([*cli, "--show-turn", turn])
            assert question in whole and reply in whole
        response = ask(prompt, "second", "recall", "Where is the survey desk located?")
        assert "Juniper Hall" in response["hookSpecificOutput"]["additionalContext"]
        assert ask(stop, "second", "recall", "Juniper Hall is the building.") == {}
        assert "systemMessage" in ask(prompt, "second", "excluded", "Please don't save this message.\nHidden phrase.")
        assert "systemMessage" in ask(stop, "second", "excluded", "Hidden response.")
        assert "Hidden" not in run([*cli, "--list", "--format", "jsonl"])
        assert "Hidden" not in (isolated / ".memory" / "audit.log").read_text(encoding="utf-8")
        connection = sqlite3.connect(isolated / ".memory" / "n3memory.db")
        try:
            connection.enable_load_extension(True)
            sqlite_vec.load(connection)
            assert connection.execute("SELECT count(*) FROM memories_vec").fetchone()[0] == 8
        finally:
            connection.close()

        with opener.open(url + "/health", timeout=2) as result:
            identity = json.load(result)
        assert Path(identity["root"]) == isolated
        memory = isolated / ".memory"
        port_record = memory / "n3mc.port.json"
        assert json.loads(port_record.read_bytes()) == {"pid": identity["pid"], "port": port}
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            replacement = reservation.getsockname()[1]
        settings = isolated / "config.json"
        config = dict(json.loads(settings.read_bytes()), server_port=replacement)
        settings.write_text(json.dumps(config), encoding="utf-8")

        assert "Re-embedded 8 record(s)" in run([*cli, "--reembed"])
        with pytest.raises(OSError):
            opener.open(url + "/health", timeout=2)
        assert not (memory / "n3mc.pid").exists() and not port_record.exists()
    finally:
        try:
            with opener.open(url + "/health", timeout=2) as result:
                identity = json.load(result)
        except OSError:
            identity = None
        if identity is not None:
            assert Path(identity["root"]) == isolated
            payload = json.dumps({"root": str(isolated)}).encode("utf-8")
            with opener.open(Request(url + "/shutdown", payload, {"Content-Type": "application/json"}), timeout=5) as result:
                assert json.load(result)["status"] == "ok"
            end = time.monotonic() + 15
            while time.monotonic() < end:
                try:
                    with opener.open(url + "/health", timeout=1):
                        pass
                except OSError:
                    break
                time.sleep(0.25)
            else:
                pytest.fail("The isolated memory server did not stop")
