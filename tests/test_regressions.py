"""Configuration, repair cursors, CLI behavior, and ownership regressions."""

import ast
import io
import inspect
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace
from urllib.error import HTTPError

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from n3memorycore_free_codex import codex_entry, exclusion, n3memory, paths
from n3memorycore_free_codex.core import database, processor


_launch_server = n3memory._launch


def test_configured_target_must_have_both_valid_keys(config):
    malformed = dict(config, connect_server_port=19002, connect_server_root="relative")
    assert n3memory.connected_target(malformed) is None
    assert "connection_incomplete" in json.loads(paths.NOTICES_FILE.read_bytes())
    valid = dict(malformed, connect_server_root=str(paths.HOME_DIR.parent / "target"))
    assert n3memory.connected_target(valid).connected
    assert "connection_incomplete" not in json.loads(paths.NOTICES_FILE.read_bytes())


def test_deleted_working_directory_does_not_break_python_command(monkeypatch):
    def missing_cwd():
        raise FileNotFoundError("working directory disappeared")

    monkeypatch.setattr(Path, "cwd", missing_cwd)
    assert paths.python_cmd()


@pytest.mark.parametrize("module", [n3memory, codex_entry])
def test_deleted_working_directory_does_not_break_entry_guard(monkeypatch, module):
    def missing_cwd():
        raise FileNotFoundError("working directory disappeared")

    path = Path(module.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    code = compile(ast.Module(body=tree.body[:4], type_ignores=[]), str(path), "exec")
    monkeypatch.setattr(os, "getcwd", missing_cwd)
    exec(code, {"__name__": "__main__", "__file__": str(path)})


def test_stop_still_writes_audit_when_cleanup_fails(monkeypatch):
    def cleanup(force):
        raise PermissionError("cannot prune an old receipt")

    monkeypatch.setattr(paths, "_cleanup", cleanup)
    event = {"session_id": "session", "turn_id": "turn"}
    assert codex_entry.handle("Stop", io.StringIO(json.dumps(event))) == 0
    assert json.loads(paths.AUDIT_LOG.read_bytes())["payload"] == event


def test_manual_search_omits_session_id_without_override(config, monkeypatch):
    sessions = []
    monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(None)))
    monkeypatch.setattr(n3memory, "recall", lambda query, cfg, target, session, *bounds: sessions.append(session) or "")
    assert n3memory.main(["--search", "query"]) == 0
    monkeypatch.setenv("N3MC_FREE_CODEX_SESSION_ID", "explicit")
    assert n3memory.main(["--search", "query"]) == 0
    assert sessions == [None, "explicit"]


def test_connected_warning_has_target_root_and_port(config, monkeypatch):
    root = paths.HOME_DIR.parent / "target"
    target = n3memory.connected_target(dict(config, connect_server_port=19002, connect_server_root=str(root)))
    monkeypatch.setattr(n3memory, "health", lambda *args: None)
    n3memory.recall("a question", config, target)
    message = json.loads(paths.NOTICES_FILE.read_bytes())["shared_server_unavailable"]["message"]
    assert str(root) in message and "19002" in message


class TestRender:
    def test_saved_is_local_time_and_weak_rows_have_their_own_heading(self):
        timestamp = "2026-01-12T04:00:00+00:00"
        strong = {"id": "strong", "timestamp": timestamp, "score": 0.5, "content": "normal row"}
        weak = dict(strong, id="weak", content="weak row", weak=True)
        data = {"results": [strong, weak], "pairs": {"turn": [strong]}}
        rendered = processor.render_memory_context("search", data)
        local = processor.datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M (UTC%z)")
        assert f"saved={local}" in rendered
        assert "## [2] score=" in rendered
        top = "## Top matches"
        weak_heading = "## Possibly related (weak matches — may be unrelated)"
        exchanges = "## Previous matching Q-A exchanges"
        assert rendered.index(top) < rendered.index(weak_heading) < rendered.index(exchanges)
        only_weak = processor.render_memory_context("search", {"results": [weak]})
        assert "_No relevant memories found._" in only_weak and "## [1] score=" in only_weak
        assert weak_heading not in processor.render_memory_context("search", {"results": [strong]})

    def test_fmt_saved_falls_back_to_utc(self, monkeypatch):
        class DateWithNoLocalConversion(processor.datetime):
            def astimezone(self, tz=None):
                raise OSError("timestamp cannot be represented in local time")

        monkeypatch.setattr(processor, "datetime", DateWithNoLocalConversion)
        assert processor.fmt_saved("1969-12-31T00:00:00+00:00") == "1969-12-31 00:00 (UTC+0000)"

    def test_connected_omission_names_thread_command(self):
        result = processor.render_memory_context("search", {"pairs_omitted": {"turn": 1}}, connected=True)
        assert "--show-turn turn" in result
        assert "--recall-thread turn" in result


def test_sqlite_vec_load_failure_has_recovery(monkeypatch):
    def fail(conn):
        raise sqlite3.OperationalError("extension cannot load")

    monkeypatch.setattr(database.sqlite_vec, "load", fail)
    with pytest.raises(sqlite3.OperationalError, match="Recovery: pip install sqlite-vec"):
        database.get_connection(paths.DB_PATH)


def test_reembed_dimension_error_includes_recovery(config, monkeypatch, capsys):
    monkeypatch.setattr(n3memory, "stop_for_reembed", lambda port: True)
    monkeypatch.setattr(processor, "embed_passage", lambda *args: [1.0, 0.0])
    assert n3memory.main(["--reembed"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("N3MC: --reembed: ")
    assert 'a different dimension needs the manual procedure in §3 "Embeddings".' in error


class TestCodeIsNotACredential:
    @pytest.mark.parametrize("text", [
        "password: Optional[str] = None", "secret = settings.SECRET_KEY",
        'access_token = token_response["access_token"]', 'api_key = "YOUR_API_KEY"',
        'password = input("Password: ")', "client_secret=client_secret,", "password=hash_password(pw)",
        'auth_token = request.headers.get("Authorization")', "password = getpass.getpass()",
        'api_key = config["api_key"]', "パスワード：忘れた場合はリセットしてください",
        "secret = secrets.token_urlsafe(32)", "password = models.CharField(max_length=128)",
        'password = self.cleaned_data["password"]', "auth_token = generate_token(user)", "password=args.password",
        "api_key=self.api_key,", 'password = request.form["password"]', "def login(username, password=None):",
        'access_token=resp.json()["access_token"]', "password: z.string().min(8)", "secret = os.urandom(32)",
        "auth_token: Optional[str] = None,", "password = db.Column(db.String(128))",
    ])
    def test_code_lines_are_saved(self, text):
        assert not exclusion.has_credential(text)

    @pytest.mark.parametrize("text", [
        "password = hunter2abc", "API_KEY=sk" + "-proj-abcdefghijklmnopqrstuvwx",
        "export GITHUB_TOKEN=gh" + "p_abcdefghijklmnopqrstuvwxyz0123",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def",
        "aws_secret_access_key = wJalrXUtnFEMI" + "/K7MDENG/bPxRfiCYEXAMPLEKEY", "-----BEGIN OPENSSH PRIVATE KEY-----",
        '"client_secret": "GOCSPX' + '-abcdefghijklmnop"', "ANTHROPIC_API_KEY=sk" + "-ant-api03-AbCdEfGhIjKlMnOpQrStUv",
        "DB_PASSWORD=Xk9mQ2vLp7", "パスワード: Xk9mQ2vLp7", "AKIA" + "IOSFODNN7EXAMPLE", "password = P@ss.word1",
    ])
    def test_secrets_are_still_detected(self, text):
        assert exclusion.has_credential(text)


class TestMoreCredentials:
    @pytest.mark.parametrize("text", [
        "token: xox" + "b-123456789012-abcdefghijklmnopqrstuvwx", "gl" + "pat-AbCdEfGhIjKlMnOpQrSt",  # split: no token-shaped literal
        "DATABASE_URL=postgres://app:S3cretPw9@db.example.com/app", 'token = "a8f5f167f44f4964e6c998dee827110c"',
        "TOKEN=a8f5f167f44f4964e6c998dee827110c",
    ])
    def test_detected(self, text):
        assert exclusion.has_credential(text)

    @pytest.mark.parametrize("text", [
        "max_tokens=4096", "token = tokenizer(text)", "token = line.split()[0]", "token: string",
        "next_token = None", "postgres://localhost:5432/app", "https://user@example.com/path",
        "The token: required field is missing",
    ])
    def test_not_detected(self, text):
        assert not exclusion.has_credential(text)


class TestSaveRefusalReview2:
    @pytest.mark.parametrize("text", [
        "今の内容はメモリに残さないで", "以降の会話は記録不要です", "これは記憶に入れないでください",
        "この件は内緒にして、保存もしないで", "これは記録しないで、お願いします", "don't log it",
    ])
    def test_refusals(self, text):
        assert exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "ログは記録しないで、標準出力に出して", "この関数の結果は保存しないでください", "変更は保存しないでね",
        "そのファイルは忘れてください", "内容の記録は不要です、とドキュメントに書いて",
        "ここでファイルを保存しないでください", "条件は保存しないで",
    ])
    def test_not_refusals(self, text):
        assert not exclusion.is_save_refusal(text)


class TestExclusionReview20261210:
    @pytest.mark.parametrize("text", [
        "変更内容は保存しないでください。", "エラーメッセージは記録しないでください。", "ログにエラーメッセージを記録しないで。",
        "フォームの入力内容は保存しないで、毎回クリアして。", "Forget it. Let's try a different approach.",
        "Forget that. Use Redis instead.", "それは忘れて、Bでやって",
    ])
    def test_ordinary_requests_are_saved(self, text):
        assert not exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "この話は忘れてください", "今の内容はメモリに残さないで", "この会話の内容は保存しないで", "覚えないでください",
        "記録しないで。", "forget this conversation", "この件は忘れて、お願いします",
    ])
    def test_refusals_stay(self, text):
        assert exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "def verify(password: SecretStr):", "interface Props { token: AccessToken }", "Bearer YOUR_ACCESS_TOKEN_HERE",
        "bypass = Xy7kq2ab", "Basic auth is used here for the admin page", "--token $TOKEN",
    ])
    def test_code_and_placeholders_are_saved(self, text):
        assert not exclusion.has_credential(text)

    @pytest.mark.parametrize("text", [
        "PGPASSWORD=Xy7kq2ab", "DB_PASS=Xy7kq2ab", "MYSQL_PWD=Xy7kq2ab",
        "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==", "--password Xy7kq2ab", "mysql -u root --password=Xy7kq2ab",
        "sk_" + "live_51HxAbCdEfGhIjKlMnOp", "hf" + "_" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345",
        "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def", "access_token: AbCdEf",
    ])
    def test_more_secrets_are_detected(self, text):
        assert exclusion.has_credential(text)

    @pytest.mark.parametrize("make", [
        lambda: "a." * 100000, lambda: "a+" * 100000, lambda: "x記録しないで、x" * 22000,
        lambda: "これは" + "x" * 200000 + "記録しないで",
    ])
    def test_long_input_stays_fast(self, make):
        text = make()
        t0 = time.monotonic()
        exclusion.is_save_refusal(text)
        exclusion.payload_has_secrets({"prompt": text})
        assert time.monotonic() - t0 < 5


class TestServerStart:
    def test_exited_child_reports_failure_without_waiting(self, config, monkeypatch):
        child = SimpleNamespace(pid=123, returncode=7, poll=lambda: 7)
        paths.PID_FILE.write_text("123", encoding="ascii")
        monkeypatch.setattr(n3memory, "health", lambda port: None)
        monkeypatch.setattr(n3memory, "sleep", lambda delay: pytest.fail("waited after child exit"))
        target = n3memory._wait_ready(config["server_port"], "version", child)
        assert target.port is None and "exit code 7" in target.problem
        assert str(paths.SERVER_LOG) in paths._notices()["server_start_failed"]["message"]
        assert paths.SERVER_START_FAILED.is_file() and not paths.PID_FILE.exists()
        assert "cooldown" in n3memory.ensure_server(config, paths.json_bytes(config)).problem

    def test_success_clears_start_failure(self, config, monkeypatch):
        paths.SERVER_START_FAILED.touch()
        paths.notify("server_start_failed", "previous failure")
        raw = paths.json_bytes(config)
        monkeypatch.setattr(n3memory, "health", lambda port: {
            "root": str(paths.HOME_DIR), "code_version": paths.compute_code_version(raw),
        })
        assert n3memory.ensure_server(config, raw).port == config["server_port"]
        assert "server_start_failed" not in paths._notices()
        assert not paths.SERVER_START_FAILED.exists()

    @pytest.mark.parametrize("pid_bytes", [b"", b"123"])
    def test_starting_server_is_never_replaced_on_timeout(self, config, monkeypatch, pid_bytes):
        paths.PID_FILE.write_bytes(pid_bytes)
        clock = iter([0, n3memory.START_WAIT])
        monkeypatch.setattr(n3memory, "monotonic", lambda: next(clock))
        monkeypatch.setattr(n3memory, "_other_ports", lambda *args: ())
        monkeypatch.setattr(n3memory, "health", lambda port: None)
        monkeypatch.setattr(n3memory, "_process", lambda pid: object() if pid == 123 else None)
        target = n3memory.ensure_server(config, paths.json_bytes(config))
        assert target.port is None and "still starting" in target.problem
        assert paths.PID_FILE.read_bytes() == pid_bytes

    def test_launch_is_detached_and_uses_the_expected_working_directory(self, monkeypatch, tmp_path):
        launches = []

        def spawn(command, **options):
            assert options["stderr"].name == str(paths.SERVER_LOG)
            launches.append((command, options))

        monkeypatch.setattr(subprocess, "Popen", spawn)
        for cwd in (tmp_path, Path(n3memory.__file__).resolve().parent.parent):
            monkeypatch.chdir(cwd)
            _launch_server()
        assert [options["cwd"] for _, options in launches] == [paths.HOME_DIR, Path(n3memory.__file__).resolve().parent.parent]
        for command, opts in launches:
            assert command[-3:] == ["-m", n3memory.MODULE, "--run-server"]
            if os.name == "nt":
                assert opts["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            else:
                assert opts["start_new_session"]

    def test_two_concurrent_starts_create_one_process(self, config, monkeypatch):
        ready = Barrier(2)
        launches = []
        raw = paths.json_bytes(config)
        child = SimpleNamespace(pid=123)
        def healthy(port):
            ready.wait(timeout=5)
            return None

        monkeypatch.setattr(n3memory, "health", healthy)
        monkeypatch.setattr(n3memory, "_process", lambda pid: child if pid == child.pid else None)
        monkeypatch.setattr(n3memory, "_other_ports", lambda *args: ())
        monkeypatch.setattr(n3memory, "_launch", lambda: launches.append(child) or child)
        monkeypatch.setattr(n3memory, "_wait_ready", lambda *args: n3memory.Server(config["server_port"]))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: n3memory.ensure_server(config, raw), range(2)))
        assert launches == [child] and paths.PID_FILE.read_text() == "123"
        assert all(result.port == config["server_port"] for result in results)

    def test_spawn_error_releases_reservation_for_next_call(self, config, monkeypatch):
        raw = paths.json_bytes(config)
        monkeypatch.setattr(n3memory, "health", lambda port: None)

        def fail():
            assert paths.PID_FILE.read_bytes() == b""
            raise OSError("cannot spawn")

        monkeypatch.setattr(n3memory, "_launch", fail)
        assert n3memory.ensure_server(config, raw).port is None
        assert not paths.PID_FILE.exists() and not paths.SERVER_START_FAILED.exists()
        monkeypatch.setattr(n3memory, "_launch", lambda: SimpleNamespace(pid=123))
        monkeypatch.setattr(n3memory, "_wait_ready", lambda *args: n3memory.Server(config["server_port"]))
        assert n3memory.ensure_server(config, raw).port == config["server_port"]


class TestSaveFailedNotice:
    @pytest.mark.parametrize("confirmation", [{"status": "ok", "count": 1}, {"status": "skipped", "count": 0, "reason": "exact_duplicate"}])
    def test_cleared_by_a_successful_server_save(self, config, monkeypatch, confirmation):
        def locked(pragma=None):
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(n3memory, "connect_checked", locked)
        assert n3memory.save_record("direct write", config)["status"] == "error"
        assert paths._notices()["save_failed"]["message"] == n3memory.FATAL_WARNING
        monkeypatch.setattr(n3memory, "_post", lambda *args: confirmation)
        target = n3memory.Server(config["server_port"], paths.HOME_DIR)
        assert n3memory.capture("server write", config, target, {})[0] == confirmation
        assert "save_failed" not in paths._notices()


class TestDbCorrupt:
    def test_two_corruptions_get_distinct_backups_and_a_notice(self, config):
        for suffix, body in (("one", b"broken first database"), ("two", b"broken second database")):
            paths.DB_PATH.write_bytes(body)
            paths.DB_PATH.with_name(paths.DB_PATH.name + "-wal").write_bytes(b"WAL " + suffix.encode())
            paths.DB_PATH.with_name(paths.DB_PATH.name + "-shm").write_bytes(b"SHM " + suffix.encode())
            n3memory.connect_checked("integrity_check").close()
        backups = sorted(paths.MEMORY_DIR.glob("*.bak"))
        assert {path.read_bytes() for path in backups} == {b"broken first database", b"broken second database"}
        assert {path.read_bytes() for path in paths.MEMORY_DIR.glob("*.bak-wal")} == {b"WAL one", b"WAL two"}
        assert {path.read_bytes() for path in paths.MEMORY_DIR.glob("*.bak-shm")} == {b"SHM one", b"SHM two"}
        assert "db_corrupt" in paths._notices()
        assert n3memory.save_record("new data", config)["status"] == "ok"

    def test_pending_sidecar_move_resumes_before_reopening(self, config, monkeypatch):
        paths.DB_PATH.write_bytes(b"broken database")
        wal = paths.DB_PATH.with_name(paths.DB_PATH.name + "-wal")
        wal.write_bytes(b"before SQLite open")
        original_replace = Path.replace

        def deny_wal_move(self, target):
            if self.name.endswith("-wal.n3mc-hold"):
                raise PermissionError("sidecar locked")
            return original_replace(self, target)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", deny_wal_move)
            assert n3memory.save_record("must not open new DB yet", config)["status"] == "error"
        assert not paths.DB_PATH.exists()
        assert n3memory._held(wal).read_bytes() == b"before SQLite open"
        assert "db_quarantine_incomplete" in paths._notices()
        assert n3memory.save_record("allow recovery", config)["status"] == "ok"
        backup_wal, = paths.MEMORY_DIR.glob("*.bak-wal")
        assert backup_wal.read_bytes() == b"before SQLite open"
        assert "db_quarantine_incomplete" not in paths._notices()
        assert "db_corrupt" in paths._notices()

    def test_direct_quick_check_runs_only_once(self, config, monkeypatch):
        calls = []
        connect = n3memory.connect_checked

        def record(pragma=None):
            calls.append(pragma)
            return connect(pragma)

        monkeypatch.setattr(n3memory, "connect_checked", record)
        assert n3memory.save_record("first", config)["status"] == "ok"
        assert n3memory.save_record("second", config)["status"] == "ok"
        assert calls == ["quick_check"]


class TestSearchShaping:
    def test_newer_version_comes_first(self, config, connection, vectors, monkeypatch):
        earlier = "[claude] Quartz survey is in room twelve."
        later = "[claude] Quartz survey is in room twenty."
        monkeypatch.setattr(processor, "embed_passage", lambda *args: vectors("quartz survey"))
        cfg = dict(config, version_min_chars=1)
        for turn, text, date in [("old", earlier, "2025-12-25"), ("new", later, "2026-01-01")]:
            assert n3memory.save_record(text, cfg, embed=True, session_id=turn, turn_id=turn)["status"] == "ok"
            connection.execute("UPDATE memories SET timestamp=? WHERE turn_id=?", (date, turn))
        without = processor.hybrid_search(connection, "quartz survey", dict(cfg, version_order_enabled=False), "old")
        assert without["results"][0]["turn_id"] == "old"
        ordered = processor.hybrid_search(connection, "quartz survey", cfg, "old")
        assert [row["turn_id"] for row in ordered["results"]] == ["new", "old"]


class TestConfig:
    @pytest.mark.parametrize("key,value,expected", [
        ("server_port", 70000, 18526), ("server_port", -1, 18526), ("server_port", True, 18526),
        ("half_life_days", 0, 90), ("search_query_max_chars", 2000.0, 2000),
        ("pair_max_chars", "3000", 3000), ("min_score", 1.5, 0.2), ("min_results", -1, 3),
        ("min_results", 0, 0), ("search_result_limit", 1366, 20), ("search_result_limit", 1365, 1365),
    ])
    def test_invalid_config_field_does_not_replace_stored_bytes(self, config, key, value, expected):
        before = paths.json_bytes(dict(config, **{key: value}, custom="keep"))
        paths.CONFIG_FILE.write_bytes(before)
        result, raw = paths.load_config()
        assert result[key] == expected and type(result[key]) is type(expected)
        assert result["custom"] == "keep" and raw == before == paths.CONFIG_FILE.read_bytes()

    def test_bad_json_recovers_ids_from_existing_database(self, config):
        n3memory.save_record("ID seed", config)
        paths.CONFIG_FILE.write_bytes(b"{unreadable")
        result, raw = paths.load_config()
        assert result["owner_id"] == config["owner_id"] and result["local_id"] == config["local_id"]
        assert paths.CONFIG_FILE.read_bytes() == raw == b"{unreadable"
        assert "config_unreadable" in json.loads(paths.NOTICES_FILE.read_bytes())

    def test_concurrent_fill_preserves_one_pair_of_ids(self, isolated):
        paths.CONFIG_FILE.write_bytes(b'{"customer_key": "keep"}')
        gate = Barrier(2)
        def read():
            gate.wait(timeout=5)
            config, _ = paths.load_config()
            return config["owner_id"], config["local_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: read(), range(2)))
        stored = json.loads(paths.CONFIG_FILE.read_bytes())
        assert ids == [(stored["owner_id"], stored["local_id"])] * 2
        assert stored["customer_key"] == "keep"

    def test_config_fingerprint_counts_code_and_ignores_json_formatting(self, tmp_path):
        package = tmp_path / "test_package"
        package.mkdir()
        source = package / "paths.py"
        source.write_text("root = 1", encoding="utf-8")
        a = paths.compute_code_version(b'{"a": 1, "b": 2}', package)
        assert a == paths.compute_code_version(b'{ "b":2,"a":1 }', package)
        assert a != paths.compute_code_version(b'{"a":2,"b":2}', package)
        source.write_text("root = 2", encoding="utf-8")
        assert a != paths.compute_code_version(b'{"a":1,"b":2}', package)


class TestNotices:
    def test_bad_notice_timestamp_is_treated_as_unseen(self):
        paths.NOTICES_FILE.write_bytes(paths.json_bytes({"sample": {"message": "review", "last_shown": "unknown"}}))
        assert paths.take_notices() == ["review"]
        assert paths.take_notices() == []
        paths.clear_notice("sample")
        assert json.loads(paths.NOTICES_FILE.read_bytes()) == {}


class TestServerDecision:
    @pytest.mark.parametrize("server,expected", [
        ("none", "none"), ("legacy", "legacy"), ("different", "foreign"),
        ("same", "ok"), ("stale", "stale"),
    ])
    def test_health_identity(self, server, expected):
        own = str(paths.HOME_DIR)
        values = {"none": None, "legacy": {"status": "ok", "root": ""},
                  "different": {"root": str(paths.HOME_DIR.parent)}, "same": {"root": own, "code_version": "good"},
                  "stale": {"root": own, "code_version": "old"}}
        assert n3memory.health_decision(values[server], "good") == expected

    @pytest.mark.parametrize("invalid_root", [[], None, "", "relative"])
    def test_invalid_explicit_root_is_not_treated_as_a_legacy_server(self, config, monkeypatch, invalid_root):
        monkeypatch.setattr(n3memory, "health", lambda port: {"root": invalid_root, "pid": 123})
        def unexpected_stop(*args):
            pytest.fail("a malformed explicit root must not enter the legacy server stop path")
        monkeypatch.setattr(n3memory, "_stop_legacy", unexpected_stop)
        target = n3memory.ensure_server(config, paths.json_bytes(config))
        assert target.port is None
        assert "port_conflict" in json.loads(paths.NOTICES_FILE.read_bytes())

    def test_legacy_response_without_root_still_checks_verified_server(self, config, monkeypatch):
        legacy = {"status": "ok"}
        attempts = []
        monkeypatch.setattr(n3memory, "health", lambda port: legacy)
        monkeypatch.setattr(n3memory, "_pid_at_port", lambda port: attempts.append(port) or 123)
        monkeypatch.setattr(n3memory, "_process", lambda pid: None)
        assert n3memory.ensure_server(config, paths.json_bytes(config)).port is None
        assert attempts == [config["server_port"]]

    def test_legacy_server_gets_shutdown_request_before_terminate(self, config, monkeypatch):
        calls = []
        legacy = {"pid": 123}
        child = SimpleNamespace(terminate=lambda: calls.append("terminate"), wait=lambda timeout: None)

        def unsupported(port, endpoint, body, timeout):
            calls.append(endpoint)
            raise HTTPError(f"http://127.0.0.1:{port}{endpoint}", 404, "not found", {}, None)

        monkeypatch.setattr(n3memory, "_process", lambda pid: child if pid == 123 else None)
        monkeypatch.setattr(n3memory, "request", unsupported)
        assert n3memory._classify(legacy, config["server_port"], "version", repair_stale=True) is None
        assert calls == ["/shutdown", "terminate"]


class TestForeignServer:
    def test_foreign_server_is_skipped_without_shutdown(self, config, monkeypatch):
        monkeypatch.setattr(n3memory, "health", lambda port: {"root": str(paths.HOME_DIR.parent)})
        target = n3memory.ensure_server(config, paths.json_bytes(config))
        assert target.port is None and "another" in target.problem
        assert "port_conflict" in json.loads(paths.NOTICES_FILE.read_bytes())


class TestServerApi:
    @pytest.mark.parametrize("method,url,body", [
        ("GET", "/health", None), ("GET", "/list", None),
        ("POST", "/buffer", {"content": "text"}), ("POST", "/search", {"query": "keyword"}),
        ("POST", "/repair", {}), ("POST", "/shutdown", {"root": "other"}),
        ("POST", "/gc", {}), ("POST", "/import", {}), ("DELETE", "/delete/id", None),
    ])
    @pytest.mark.parametrize("headers", [{"Host": "other.example:18526"}, {"Origin": "null"}, {"Origin": "http://invalid"}])
    def test_every_route_rejects_foreign_host_or_origin(self, client, method, url, body, headers):
        assert client.request(method, url, headers=headers, json=body).status_code == 403

    def test_localhost_header_is_accepted(self, client):
        assert client.get("/health", headers={"Host": "localhost:18526"}).status_code == 200

    @pytest.mark.parametrize("handler", [n3memory.api_buffer, n3memory.api_search, n3memory.api_list, n3memory.api_repair])
    def test_database_handlers_run_outside_event_loop(self, handler):
        assert not inspect.iscoroutinefunction(handler)

    def test_shutdown_checks_exact_data_root(self, client):
        assert client.post("/shutdown", json={"root": str(paths.HOME_DIR.parent)}).status_code == 403


    def test_repair_endpoint_and_prompt_are_limited_to_200(self, client, config, monkeypatch):
        from test_codex_hooks import send

        for index in range(205):
            assert n3memory.save_record(f"unindexed item {index}", config)["status"] == "ok"
        with n3memory.open_db() as conn:
            for key, value in (("fts_punct_cleaned", "1"), ("fts_text_rules", "3"), ("fts_bigram", "1")):
                database.set_meta(conn, key, value)
        assert client.post("/repair", json={"max_records": 200}).json()["count"] == 200
        assert client.post("/repair", json={"max_records": 200}).json()["count"] == 5
        requests = []

        def post(port, path, body, timeout):
            requests.append((path, body))
            if path == "/search":
                return {"results": []}
            return {"status": "ok", "count": 1}

        monkeypatch.setattr(n3memory, "prepare", lambda: (config, n3memory.Server(config["server_port"])))
        monkeypatch.setattr(n3memory, "_post", post)
        assert send("UserPromptSubmit", "ordinary topic") == 0
        assert requests[0] == ("/repair", {"max_records": 200})


class TestHousekeeping:
    def test_explicit_stop_prunes_and_rotates(self, monkeypatch):
        past = time.time() - 31 * 86400
        expired = exclusion.marker_path("s", "old")
        expired.touch()
        os.utime(expired, (past, past))
        retained = exclusion.marker_path("s", "new")
        retained.touch()
        receipt = paths.MEMORY_DIR / "audit_receipts" / "aa" / "old"
        receipt.parent.mkdir(parents=True)
        receipt.touch()
        os.utime(receipt, (past, past))
        paths.AUDIT_LOG.write_text("audit content", encoding="utf-8")
        monkeypatch.setattr(paths, "AUDIT_LIMIT", 1)
        assert n3memory.main(["--stop"]) == 0
        assert not expired.exists() and retained.exists() and not receipt.exists()
        assert paths.AUDIT_LOG.with_name("audit.log.1").read_text(encoding="utf-8") == "audit content"


class TestChunkSentences:
    def test_chunks_prefer_japanese_boundary_and_number_nonblank_only(self):
        chunks = processor.chunk_text("これは前半です。これは後半です。", max_chars=11, overlap=0)
        assert chunks == ["これは前半です。", "これは後半です。"]
        assert processor.add_chunk_prefixes([chunks[0], " \t", chunks[1]], "user") == [
            "[user 1/2] これは前半です。", "[user 2/2] これは後半です。"]


class TestModelRetry:
    def test_model_failure_retries_once_per_model(self, monkeypatch):
        monkeypatch.setattr(processor, "_models", {})
        monkeypatch.setattr(processor, "_failed", {})
        attempts = []
        def load(name):
            attempts.append(name)
            if name == "missing":
                raise OSError("uncached")
            return name
        monkeypatch.setattr(processor, "_load_model", load)
        for attempt in range(2):
            with pytest.raises((OSError, RuntimeError)):
                processor.get_model("missing")
        assert processor.get_model("other") == "other"
        assert attempts == ["missing", "other"]


class TestTimeBounds:
    def test_date_bounds_are_utc_with_microseconds(self):
        first, last = n3memory.parse_bounds("2026-03-05T12:34:56.123456+09:00", "2026-03-05T12:00Z")
        assert first == "2026-03-05T03:34:56.123456+00:00"
        assert last == "2026-03-05T12:00:00.000000+00:00"
        assert n3memory.parse_bounds("1969-01-01", "9999-12-31")[0].endswith("+00:00")

    @pytest.mark.parametrize("command", [["--search", "subject"], ["--list"]])
    @pytest.mark.parametrize("bound", ["2026-01-01T09:00+00:60", "2026-01-01X09:00"])
    def test_invalid_iso_datetime_is_a_cli_usage_error(self, command, bound, capsys):
        assert n3memory.main([*command, "--since", bound]) == 2
        output = capsys.readouterr()
        assert output.out == "" and "--since: cannot read" in output.err
        assert not paths.DB_PATH.exists()


class TestWeakMatches:
    def test_weak_matches_do_not_create_exchanges(self, config, connection, vectors):
        n3memory.save_record("needle in a large unrelated section", config, embed=True, turn_id="weak")
        result = processor.hybrid_search(connection, "needle", dict(config, min_score=1))
        assert result["results"][0]["weak"] is True
        assert result["pairs"] == {}
        result = processor.hybrid_search(connection, "needle", dict(config, min_score=1, min_results=0))
        assert result["results"] == []



class TestFtsQuoting:
    def test_symbols_and_operators_do_not_break_match(self, config, connection, vectors):
        n3memory.save_record("path and marker alpha", config)
        query = 'C:\\Users\\test #tag = @a * $b % AND OR NOT "alpha"'
        assert database.search_fts(connection, query, 10)
        assert processor.hybrid_search(connection, query, config)["results"]
        assert database.fts_terms("AI 東京") == []
        assert len(database.fts_terms(" ".join(f"word{n}" for n in range(100)))) == 40


class TestVectorFilter:
    def test_since_filter_runs_before_return_limit(self, config, connection, vectors):
        n3memory.save_record("alpha", config, embed=True)
        n3memory.save_record("beta", config, embed=True)
        connection.execute("UPDATE memories SET timestamp='2020-01-01' WHERE content='alpha'")
        row, = database.search_vector(connection, vectors("alpha"), 1, since="2025-01-01")
        assert row["content"] == "beta"


class TestNoSimilarityDedup:
    def test_only_exact_text_in_the_same_scope_is_suppressed(self, config, vectors, monkeypatch):
        monkeypatch.setattr(processor, "embed_passage", lambda *args: vectors("identical vectors"))
        for text, turn in (("first text", "same"), ("similar text", "same"), ("first text", "other")):
            assert n3memory.save_record(text, config, embed=True, turn_id=turn)["status"] == "ok"
        assert n3memory.save_record("first text", config, turn_id="same")["reason"] == "exact_duplicate"
        assert n3memory.save_record("first text", config)["reason"] == "exact_duplicate"


class TestRecallThread:
    def test_absent_session_only_returns_the_seed_exchange(self, config, connection):
        for turn in ("older", "seed", "newer"):
            n3memory.save_record("test record", config, turn_id=turn)
        connection.execute("UPDATE memories SET session_id=NULL WHERE turn_id='seed'")
        assert [row["turn_id"] for row in n3memory._thread(connection, "seed", 1, 1)] == ["seed"]


class TestPurifyBeforeChunk:
    def test_long_fences_are_removed_before_the_reply_is_chunked(self, config, monkeypatch):
        from test_codex_hooks import send

        monkeypatch.setattr(n3memory, "ensure_server", lambda *args: n3memory.Server(None))
        body = "opening paragraph\n```python\n" + "x" * 500 + "\n```\nprose kept\n```\n" + "y" * 500 + "\n```\nend"
        assert send("Stop", body) == 0
        with n3memory.open_existing() as conn:
            row, = database.get_memories_by_turn_id(conn, "turn")
        assert row["content"] == "[claude] opening paragraph\n[code omitted]\nprose kept\n[code omitted]\nend"


class TestPackaging:
    def test_psutil_is_a_dependency(self):
        manifest = Path(n3memory.__file__).resolve().parent.parent / "pyproject.toml"
        dependencies = manifest.read_text(encoding="utf-8").split("dependencies = [", 1)[1].split("]", 1)[0]
        assert '"psutil' in dependencies


class TestIterationMarkCjk:
    def test_repair_indexes_iteration_marks_once(self, config, connection, vectors):
        n3memory.save_record("佐々木は時々出かける", config, embed=True)
        original = database.get_all_memories(connection)
        database.set_meta(connection, "fts_punct_cleaned", "1")
        database.set_meta(connection, "fts_bigram", "1")
        database.set_meta(connection, "fts_text_rules", "2")
        connection.execute("UPDATE memories_fts_bi SET content='legacy'")
        assert n3memory.run_repair(connection, config) == 1
        for query in ("佐々木", "時々"):
            assert database.search_fts(connection, query, 10, bigram=True)
        assert n3memory.run_repair(connection, config) == 0
        assert database.get_all_memories(connection) == original


class TestBigramRepair:
    def test_repair_covers_missing_bigram_rows_in_bounded_calls(self, config, connection, vectors):
        for name in ("alpha", "beta", "gamma"):
            n3memory.save_record(name, config, embed=True)
        n3memory.run_repair(connection, config)
        connection.execute("DELETE FROM memories_fts_bi")
        assert [n3memory.run_repair(connection, config, 1) for _ in range(4)] == [1, 1, 1, 0]
        assert connection.execute("SELECT count(*) FROM memories_fts_bi").fetchone()[0] == 3


class TestModelSnapshot:
    @pytest.mark.parametrize("available", [True, False])
    def test_model_name_failure_uses_local_snapshot_when_available(self, monkeypatch, isolated, available):
        name = "test-model"
        local = isolated / "snapshot"
        calls = []
        original = OSError("model name lookup failed")

        def load(model, **kwargs):
            calls.append(model)
            if model == name:
                raise original
            return model

        def snapshot(model, local_files_only):
            assert model == name and local_files_only
            if not available:
                raise OSError("no snapshot")
            return str(local)

        transformers = ModuleType("sentence_transformers")
        transformers.SentenceTransformer = load
        hub = ModuleType("huggingface_hub")
        hub.snapshot_download = snapshot
        monkeypatch.setitem(sys.modules, "sentence_transformers", transformers)
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
        if available:
            assert processor._load_model(name) == str(local)
            assert calls == [name, str(local)]
        else:
            with pytest.raises(OSError) as failure:
                processor._load_model(name)
            assert failure.value is original



class TestSaveRefusalSameRule:
    """The save-refusal rule shared by N3MC Free, Pro, MCP Pro and the Arnolf edition."""

    @pytest.mark.parametrize("text", [
        "今の内容はメモリに残さないで", "以降の会話は記録不要です", "これは記憶に入れないでください",
        "この件は内緒にして、保存もしないで", "これは記録しないで、お願いします", "保存はやめてください",
        "今のは忘れて。", "Please forget what I just said", "ここだけの話ですが、来月辞めます",
        "I don't want this to be saved.", "この話は忘れてください",
    ])
    def test_refusals(self, text):
        assert exclusion.is_save_refusal(text)

    @pytest.mark.parametrize("text", [
        "ログは記録しないで、標準出力に出して", "この関数の結果は保存しないでください", "変更は保存しないでね",
        "そのファイルは忘れてください", "内容の記録は不要です、とドキュメントに書いて",
        "ここでファイルを保存しないでください", "条件は保存しないで", "Never store this in the session; use a cookie.",
        "Don't forget that the deploy is tomorrow", "forget this bug, the real issue is X",
        "ファイルの保存はやめて、メモリで処理するように直して",
    ])
    def test_not_refusals(self, text):
        assert not exclusion.is_save_refusal(text)
