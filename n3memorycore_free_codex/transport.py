"""Loopback HTTP and ownership-checked resident server lifecycle."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from . import paths, state

MODULE = "n3memorycore_free_codex.n3memory"
START_WAIT = 60
_START_COOLDOWN = 300
_opener = build_opener(ProxyHandler({}))


def request(port, endpoint, body=None, timeout=30):
    raw = None if body is None else state.json_bytes(body)
    message = Request(f"http://127.0.0.1:{port}{endpoint}", data=raw,
                      headers={"Content-Type": "application/json"} if raw is not None else {})
    with _opener.open(message, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("server response is not a JSON object")
    return data


def health(port, timeout=1):
    try:
        return request(port, "/health", timeout=timeout)
    except (HTTPError, URLError, OSError, ValueError):
        return None


def same_root(left, right):
    return (isinstance(left, (str, Path)) and bool(str(left).strip()) and os.path.isabs(left)
            and os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right)))


def health_decision(response, version):
    if response is None:
        return "none"
    root = response.get("root")
    if not isinstance(root, str) or not root.strip() or not os.path.isabs(root):
        return "legacy"
    if not same_root(root, paths.HOME_DIR):
        return "foreign"
    return "ok" if response.get("code_version") == version else "stale"


def _mtime_age(file):
    try:
        return time() - file.stat().st_mtime
    except FileNotFoundError:
        return float("inf")


def _pid():
    try:
        data = paths.PID_FILE.read_text(encoding="ascii").strip()
        return int(data) if data.isdecimal() and len(data) < 12 and int(data) > 0 else None
    except (OSError, ValueError):
        return None


def _process(pid):
    if type(pid) is not int or not 0 < pid < 2**32:
        return None
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        arguments = process.cmdline()
        env = process.environ()
        candidate = env.get("N3MC_FREE_CODEX_HOME")
        if candidate:
            home = os.path.abspath(os.path.expanduser(candidate))
        else:
            user_home = env.get("USERPROFILE") if os.name == "nt" else env.get("HOME")
            if not user_home:
                return None
            home = Path(user_home) / ".n3mc-free-codex"
        if MODULE in arguments and "--run-server" in arguments and same_root(home, paths.HOME_DIR):
            return process
    except (psutil.Error, OSError, ValueError):
        pass
    return None


def _pid_at_port(port):
    try:
        import psutil
        return next((c.pid for c in psutil.net_connections(kind="tcp")
                     if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port), None)
    except (ImportError, OSError):
        return None
    except Exception:
        return None


def _drop_pid(pid):
    with state.lock(paths.MEMORY_DIR / "pid.lock"):
        if _pid() == pid:
            paths.PID_FILE.unlink(missing_ok=True)
            try:
                paths.PID_FILE.with_suffix(".port.json").unlink(missing_ok=True)
            except OSError as error:
                state.diagnostic(f"N3MC: could not remove the server port record: {error}")


def stop_owned(port, response=None):
    response = response if response is not None else health(port)
    if response is None:
        return True
    if not same_root(response.get("root"), paths.HOME_DIR):
        return False
    try:
        acknowledged = request(port, "/shutdown", {"root": str(paths.HOME_DIR)}, timeout=5)
        if acknowledged.get("status") == "ok":
            end = monotonic() + 15
            while monotonic() < end:
                current = health(port)
                if current is None or not same_root(current.get("root"), paths.HOME_DIR):
                    return True
                sleep(0.2)
    except HTTPError as error:
        if error.code in (404, 405) and _stop_legacy(port, response):
            return True
    except (OSError, ValueError):
        pass
    state.notify("stale_server", "Cannot stop the old server. Check server_port and restart the memory server manually.")
    return False


def _stop_legacy(port, response):
    pid = response.get("pid") or _pid_at_port(port)
    process = _process(pid)
    if process is None:
        return False
    try:
        process.terminate()
        process.wait(timeout=15)
        _drop_pid(pid)
        return True
    except Exception as error:
        state.diagnostic(f"N3MC: owned legacy server could not stop: {error}")
        return False


def _other_ports(process, current_port):
    ports = set()
    try:
        recorded = json.loads(paths.PID_FILE.with_suffix(".port.json").read_bytes())
        if isinstance(recorded, dict) and recorded.get("pid") == process.pid:
            port = recorded.get("port")
            if type(port) is int and 1 <= port <= 65535 and port != current_port:
                ports.add(port)
    except (OSError, ValueError):
        pass
    try:
        import psutil
        ports.update(item.laddr.port for item in process.net_connections(kind="tcp")
                     if item.status == psutil.CONN_LISTEN and item.laddr.port != current_port)
    except Exception:
        pass
    return ports


def stop_for_reembed(port):
    """Stop this data root's server, also checking a port used before a config edit."""
    process = _process(_pid())
    previous_ports = _other_ports(process, port) if process is not None else set()
    stopped = False
    for candidate in [port, *sorted(previous_ports)]:
        response = health(candidate)
        if response and same_root(response.get("root"), paths.HOME_DIR):
            if not stop_owned(candidate, response):
                return False
            if same_root((health(candidate) or {}).get("root"), paths.HOME_DIR):
                return False
            stopped = True
        elif candidate in previous_ports:
            return False
    return stopped or process is None


@dataclass(frozen=True)
class Server:
    port: int | None
    root: Path | None = None
    connected: bool = False
    problem: str = ""

    def call(self, endpoint, body, *, timeout=30):
        if self.port is None:
            raise OSError(self.problem)
        if self.connected and not same_root((health(self.port, 5) or {}).get("root"), self.root):
            message = f"The connected N3MC server is unavailable or belongs to another folder (port {self.port})."
            state.notify("shared_server_unavailable", message)
            raise OSError(message)
        if self.connected:
            state.clear_notice("shared_server_unavailable")
        return request(self.port, endpoint, body, timeout=timeout)


def connected_target(cfg):
    port, root = cfg["connect_server_port"], cfg["connect_server_root"]
    if port is None and root is None:
        state.clear_notice("connection_incomplete")
        state.clear_notice("shared_server_unavailable")
        return None
    if (type(port) is int and 1 <= port <= 65535 and isinstance(root, str) and root.strip()
            and os.path.isabs(root) and not same_root(root, paths.HOME_DIR)):
        state.clear_notice("connection_incomplete")
        return Server(port, Path(root), True)
    state.notify("connection_incomplete", "Set both connect_server_port and connect_server_root to valid values. "
                 "This folder keeps its own memory until then.")
    state.clear_notice("shared_server_unavailable")
    return None


def _classify(response, port, version, *, repair_stale=False):
    verdict = health_decision(response, version)
    if verdict == "legacy" and repair_stale and "root" not in response and _stop_legacy(port, response):
        return None
    if verdict in ("legacy", "foreign"):
        state.notify("port_conflict", f"Port {port} belongs to an unverified or different memory server.")
        return Server(None, problem="the configured port belongs to another or unverified memory server")
    if verdict == "stale" and repair_stale and stop_owned(port, response):
        return None
    if verdict in ("ok", "stale"):
        paths.SERVER_START_FAILED.unlink(missing_ok=True)
        for key in ("port_conflict", "server_start_failed"):
            state.clear_notice(key)
        if verdict == "ok":
            state.clear_notice("stale_server")
        return Server(port, paths.HOME_DIR)
    return None


def _wait_ready(port, version, child=None):
    end = monotonic() + START_WAIT
    while monotonic() < end:
        result = _classify(health(port), port, version)
        if result is not None:
            return result
        if child is not None and child.poll() is not None:
            message = f"The N3MC memory server could not start (exit {child.returncode}). See {paths.SERVER_LOG}."
            paths.SERVER_START_FAILED.touch()
            state.notify("server_start_failed", message)
            pid = _pid()
            if pid == child.pid or _process(pid) is None:
                _drop_pid(pid)
            return Server(None, problem=message)
        sleep(0.5)
    return Server(None, problem="the memory server is still starting")


def _launch():
    flags = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
             if os.name == "nt" else {"start_new_session": True})
    command = paths.python_cmd()
    package_parent = Path(__file__).resolve().parent.parent
    in_checkout = Path.cwd() == package_parent and "-I" not in command and "-P" not in command
    env = dict(os.environ, N3MC_FREE_CODEX_HOME=str(paths.HOME_DIR), N3MC_FREE_CODEX_RESERVED_PID="1")
    with paths.SERVER_LOG.open("ab") as stream:
        if stream.tell() > 1024 * 1024:
            stream.truncate(0)
        return subprocess.Popen([*command, "-m", MODULE, "--run-server"], env=env,
                                cwd=package_parent if in_checkout else paths.HOME_DIR,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream, **flags)


def ensure_server(cfg, raw):
    port, version = cfg["server_port"], state.compute_code_version(raw)
    result = _classify(health(port), port, version, repair_stale=True)
    if result is not None:
        return result
    if _mtime_age(paths.SERVER_START_FAILED) < _START_COOLDOWN:
        return Server(None, problem="the memory server is in its restart cooldown")
    pid = _pid()
    owned = _process(pid)
    if owned:
        for old_port in _other_ports(owned, port):
            previous = health(old_port)
            if previous and same_root(previous.get("root"), paths.HOME_DIR) and stop_owned(old_port, previous):
                _drop_pid(pid)
                break
        else:
            return _wait_ready(port, version)
    try:
        with state.lock(paths.MEMORY_DIR / "pid.lock"):
            if paths.PID_FILE.exists():
                try:
                    import psutil
                except ImportError:
                    psutil = None
                pid_now = _pid()
                fresh = _mtime_age(paths.PID_FILE) < START_WAIT
                starting = ((pid_now is None and fresh) or (psutil is None and fresh)
                            or bool(_process(pid_now)))
                if not starting:
                    paths.PID_FILE.unlink()
            else:
                starting = False
            child = None
            if not starting:
                paths.PID_FILE.touch(exist_ok=False)
                try:
                    child = _launch()
                    paths.PID_FILE.write_text(str(child.pid), encoding="ascii")
                except OSError:
                    paths.PID_FILE.unlink(missing_ok=True)
                    raise
        return _wait_ready(port, version, child)
    except OSError as error:
        state.diagnostic(f"N3MC: could not start the memory server: {error}")
        return Server(None, problem="the memory server could not be started")


def claim_server_pid(port):
    reserved = os.environ.pop("N3MC_FREE_CODEX_RESERVED_PID", None) == "1"
    with state.lock(paths.MEMORY_DIR / "pid.lock"):
        if reserved:
            import psutil
            parents = {process.pid for process in psutil.Process().parents()}
            if not paths.PID_FILE.exists() or _pid() not in parents | {os.getpid()}:
                raise FileExistsError("the startup reservation does not belong to this server")
        else:
            paths.PID_FILE.touch(exist_ok=False)
        paths.PID_FILE.write_text(str(os.getpid()), encoding="ascii")
        try:
            state.atomic_write(paths.PID_FILE.with_suffix(".port.json"), state.json_bytes({
                "pid": os.getpid(), "port": port,
            }))
        except OSError as error:
            state.diagnostic(f"N3MC: could not record the server port: {error}")
