"""Offline, self-contained tests for bootstrap/launcher.py.

The real Streamlit application is never started here.  Process spawning and
health polling are covered with fakes, while the single-instance lock, TCP
port probing and HTTP health parsing are exercised against real local
resources (a temporary lock file, 127.0.0.1 sockets and a tiny stdlib HTTP
server on an ephemeral port).

Supervisor ("restart and update") decisions are driven by monkeypatching the
narrow updater/launcher collaborators and using scripted fake processes, so
every branch returns deterministically without sleeping for real.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bootstrap import launcher, updater

BOOTSTRAP_DIR = Path(__file__).resolve().parents[1] / "bootstrap"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Shared helpers and fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Keep the outer environment and any HTTP proxy out of the tests."""

    for name in (
        "RANKWATCH_PORT",
        "RANKWATCH_HOME",
        "RANKWATCH_DATA_DIR",
        "RANKWATCH_DB",
        "RANKWATCH_LAUNCHED_BY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _free_port() -> int:
    """Return a port that is currently free on 127.0.0.1."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeProc:
    """A minimal Popen stand-in whose ``poll()`` replays a scripted sequence.

    ``poll()`` returns the next scripted value; once the script is exhausted it
    keeps returning the last non-None exit code (or ``None`` if never exited).
    """

    def __init__(self, *polls: int | None) -> None:
        self._polls: list[int | None] = list(polls)
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self._polls:
            value = self._polls.pop(0)
            if value is not None:
                self.returncode = value
            return value
        return self.returncode


class StopFake:
    """Fake process recording terminate/kill/wait calls for _stop_process tests."""

    def __init__(
        self,
        *,
        poll_value: int | None = None,
        terminate_raises: bool = False,
        wait_raises: list[BaseException | None] | None = None,
    ) -> None:
        self.returncode = poll_value
        self.terminate_raises = terminate_raises
        self.wait_raises = list(wait_raises or [])
        self.terminated = 0
        self.killed = 0
        self.waits: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if self.terminate_raises:
            raise OSError("terminate refused")

    def kill(self) -> None:
        self.killed += 1

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.wait_raises:
            exc = self.wait_raises.pop(0)
            if exc is not None:
                raise exc
        self.returncode = 0
        return 0


class FakeTime:
    """Deterministic clock used to exercise the spawn-retry deadline."""

    def __init__(self, start: float = 1000.0, step: float = 0.1) -> None:
        self.now = start
        self.step = step
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# --- real localhost health server ------------------------------------------


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        status = int(getattr(self.server, "health_status", 200))
        body = bytes(getattr(self.server, "health_body", b"ok"))
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class _HealthServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    health_status = 200
    health_body = b"ok"


@pytest.fixture
def health_server():
    """Start tiny 127.0.0.1 HTTP servers returning a configurable health reply."""

    servers: list[_HealthServer] = []

    def start(status: int = 200, body: bytes = b"ok") -> int:
        server = _HealthServer(("127.0.0.1", 0), _HealthHandler)
        server.health_status = status
        server.health_body = body
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        servers.append(server)
        return int(server.server_address[1])

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 1. _log, _read_port, base_url, _child_env, streamlit_command
# ---------------------------------------------------------------------------


def test_log_prints_and_appends_timestamped_line(tmp_path, capsys):
    root = tmp_path / "root"
    launcher._log(root, "hello world")

    out = capsys.readouterr().out
    log_path = root / ".update" / "launcher.log"
    assert log_path.is_file()
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("[")
    assert lines[0].endswith("] hello world")
    assert "hello world" in out
    assert out.strip() == lines[0]


def test_log_appends_multiple_lines(tmp_path, capsys):
    root = tmp_path / "root"
    launcher._log(root, "first")
    launcher._log(root, "second")
    capsys.readouterr()

    lines = (root / ".update" / "launcher.log").read_text(encoding="utf-8").splitlines()
    assert [line.split("] ", 1)[1] for line in lines] == ["first", "second"]


def test_log_tolerates_unwritable_log_path(tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (root / ".update").write_text("this is a file, not a directory", encoding="utf-8")

    launcher._log(root, "still printed")  # must not raise

    out = capsys.readouterr().out
    assert "still printed" in out


def test_log_tolerates_broken_stdout(tmp_path, capsys, monkeypatch):
    root = tmp_path / "root"

    def broken_print(*args, **kwargs):
        raise OSError("stdout closed")

    monkeypatch.setattr("builtins.print", broken_print)
    launcher._log(root, "only in file")  # must not raise

    content = (root / ".update" / "launcher.log").read_text(encoding="utf-8")
    assert "only in file" in content


def test_base_url_uses_loopback():
    assert launcher.base_url(8501) == "http://127.0.0.1:8501"
    assert launcher.base_url(1) == "http://127.0.0.1:1"
    assert launcher.base_url(65535) == "http://127.0.0.1:65535"


@pytest.mark.parametrize("port", [1, 80, 8501, 65535])
def test_read_port_accepts_argument_in_range(port, monkeypatch):
    monkeypatch.setenv("RANKWATCH_PORT", "9999")
    assert launcher._read_port(port) == port  # explicit argument wins over env


def test_read_port_defaults_to_8501(monkeypatch):
    assert launcher._read_port() == 8501
    assert launcher._read_port(None) == 8501


def test_read_port_reads_environment(monkeypatch):
    monkeypatch.setenv("RANKWATCH_PORT", "9123")
    assert launcher._read_port() == 9123
    assert launcher._read_port(None) == 9123
    assert launcher._read_port(8765) == 8765


@pytest.mark.parametrize(
    "raw",
    ["abc", "", "  ", "8501.5", "12x", "0x10"],
)
def test_read_port_rejects_non_integer_environment(raw, monkeypatch):
    monkeypatch.setenv("RANKWATCH_PORT", raw)
    with pytest.raises(launcher.LauncherError, match="RANKWATCH_PORT 非法"):
        launcher._read_port()


@pytest.mark.parametrize("raw", ["0", "-1", "65536", "99999"])
def test_read_port_rejects_out_of_range_environment(raw, monkeypatch):
    monkeypatch.setenv("RANKWATCH_PORT", raw)
    with pytest.raises(launcher.LauncherError, match="端口超出范围"):
        launcher._read_port()


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_read_port_rejects_out_of_range_argument(port, monkeypatch):
    monkeypatch.setenv("RANKWATCH_PORT", "8501")
    with pytest.raises(launcher.LauncherError, match="端口超出范围"):
        launcher._read_port(port)


def test_child_env_injects_runtime_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    for name in ("PYTHONUTF8", "PYTHONIOENCODING", "PYTHONUNBUFFERED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RANKWATCH_PORT", "8501")
    monkeypatch.setenv("MY_CUSTOM_FLAG", "keep-me")
    root = tmp_path / "install"

    env = launcher._child_env(root, 8765)

    assert env["PYTHONPATH"] == str(root / "src")
    assert env["RANKWATCH_LAUNCHED_BY"] == "launcher"
    assert env["RANKWATCH_PORT"] == "8765"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["MY_CUSTOM_FLAG"] == "keep-me"
    # The returned mapping is a copy: mutating it must not leak into os.environ.
    env["RANKWATCH_PORT"] = "1"
    assert os.environ["RANKWATCH_PORT"] == "8501"


def test_child_env_prepends_existing_pythonpath(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/custom/one" + os.pathsep + "/custom/two")
    env = launcher._child_env(tmp_path / "root", 8501)
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == str(tmp_path / "root" / "src")
    assert parts[1:] == ["/custom/one", "/custom/two"]


def test_child_env_keeps_preexisting_python_tuning(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "gbk")
    monkeypatch.setenv("PYTHONUNBUFFERED", "0")
    env = launcher._child_env(tmp_path / "root", 8501)
    assert env["PYTHONUTF8"] == "0"
    assert env["PYTHONIOENCODING"] == "gbk"
    assert env["PYTHONUNBUFFERED"] == "0"


def test_streamlit_command_targets_app_on_loopback(tmp_path):
    root = tmp_path / "install"
    cmd = launcher.streamlit_command(root, 8765)
    assert cmd == [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(root / "src" / "rankwatch" / "app.py"),
        "--server.address",
        "127.0.0.1",
        "--server.port",
        "8765",
        "--server.headless",
        "true",
        "--server.fileWatcherType",
        "none",
        "--browser.gatherUsageStats",
        "false",
    ]


def test_streamlit_command_is_safe_for_paths_with_spaces(tmp_path):
    root = tmp_path / "my install dir"
    cmd = launcher.streamlit_command(root, 8501)
    # Passed as an argv element, never through a shell string.
    assert cmd[4] == str(root / "src" / "rankwatch" / "app.py")
    assert " " in cmd[4]


# ---------------------------------------------------------------------------
# 2. SingleInstanceLock
# ---------------------------------------------------------------------------


def test_lock_creates_parent_dirs_file_and_releases(tmp_path):
    path = tmp_path / "deep" / "nested" / "launcher.lock"
    lock = launcher.SingleInstanceLock(path)

    assert lock.acquire() is True
    assert path.is_file()
    assert lock._fh is not None

    lock.release()
    assert lock._fh is None
    assert not lock._locked
    # Windows locks byte ranges at the OS level, so read the content after release.
    assert path.read_bytes() == b"1"
    # The lock file is kept on disk after release; a new launcher can re-lock it.
    assert path.is_file()
    again = launcher.SingleInstanceLock(path)
    assert again.acquire() is True
    again.release()


def test_lock_second_holder_is_rejected_until_release(tmp_path):
    path = tmp_path / "launcher.lock"
    first = launcher.SingleInstanceLock(path)
    second = launcher.SingleInstanceLock(path)

    assert first.acquire() is True
    assert second.acquire() is False
    assert second._fh is None
    assert second._locked is False

    first.release()
    assert second.acquire() is True
    second.release()


def test_lock_release_is_idempotent_and_allows_relock(tmp_path):
    path = tmp_path / "launcher.lock"
    lock = launcher.SingleInstanceLock(path)
    assert lock.acquire() is True
    lock.release()
    lock.release()  # no-op
    assert lock._fh is None

    other = launcher.SingleInstanceLock(path)
    assert other.acquire() is True
    other.release()


def test_lock_reuses_file_with_existing_content(tmp_path):
    path = tmp_path / "launcher.lock"
    path.write_bytes(b"xyz")
    lock = launcher.SingleInstanceLock(path)
    assert lock.acquire() is True
    lock.release()
    # Existing content is only written when the file is empty; never truncated.
    assert path.read_bytes() == b"xyz"


def test_lock_can_be_acquired_again_by_same_object(tmp_path):
    path = tmp_path / "launcher.lock"
    lock = launcher.SingleInstanceLock(path)
    assert lock.acquire() is True
    lock.release()
    assert lock.acquire() is True
    lock.release()


def test_lock_is_os_backed_across_processes(tmp_path):
    """A second *process* must observe the lock held by this test process."""

    path = tmp_path / "launcher.lock"
    lock = launcher.SingleInstanceLock(path)
    assert lock.acquire() is True

    script = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            "sys.path.insert(0, sys.argv[2])",
            "import launcher",
            "lock = launcher.SingleInstanceLock(Path(sys.argv[1]))",
            "print('acquired' if lock.acquire() else 'locked')",
            "lock.release()",
        ]
    )

    def run_child() -> str:
        completed = subprocess.run(
            [sys.executable, "-c", script, str(path), str(BOOTSTRAP_DIR)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert completed.returncode == 0, completed.stderr
        return completed.stdout.strip()

    try:
        assert run_child() == "locked"
    finally:
        lock.release()
    assert run_child() == "acquired"


# ---------------------------------------------------------------------------
# 3. Port probing, health checks and process lifecycle
# ---------------------------------------------------------------------------


def test_port_in_use_detects_listening_socket_and_release():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = int(sock.getsockname()[1])
    try:
        assert launcher._port_in_use(port) is True
    finally:
        sock.close()
    deadline = time.monotonic() + 2.0
    while launcher._port_in_use(port) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert launcher._port_in_use(port) is False


def test_port_in_use_returns_false_for_free_port():
    assert launcher._port_in_use(_free_port()) is False


def test_health_ok_accepts_ok_body(health_server):
    port = health_server(200, b"ok")
    assert launcher._health_ok(port, timeout=2.0) is True


@pytest.mark.parametrize("body", [b"ok\n", b" ok \r\n", b"OK"])
def test_health_ok_reads_and_strips_body(health_server, body):
    # "OK" is not "ok": only the exact lowercase token counts as healthy.
    port = health_server(200, body)
    assert launcher._health_ok(port, timeout=2.0) is (body != b"OK")


@pytest.mark.parametrize("body", [b"nope", b"", b"ok-but-more", b'{"status":"ok"}'])
def test_health_ok_rejects_unexpected_body(health_server, body):
    port = health_server(200, body)
    assert launcher._health_ok(port, timeout=2.0) is False


@pytest.mark.parametrize("status", [500, 503, 404])
def test_health_ok_rejects_non_200_status(health_server, status):
    port = health_server(status, b"ok")
    assert launcher._health_ok(port, timeout=2.0) is False


def test_health_ok_returns_false_when_nothing_listens():
    assert launcher._health_ok(_free_port(), timeout=0.3) is False


def test_wait_for_health_returns_true_on_real_healthy_server(health_server):
    port = health_server(200, b"ok")
    proc = FakeProc(None)  # stays alive
    assert launcher.wait_for_health(proc, port, timeout=5.0, interval=0.05) is True


def test_wait_for_health_returns_false_when_process_exits(health_server):
    port = health_server(200, b"ok")
    proc = FakeProc(2)  # already exited before the first health probe
    started = time.monotonic()
    assert launcher.wait_for_health(proc, port, timeout=5.0, interval=0.05) is False
    assert time.monotonic() - started < 2.0


def test_wait_for_health_returns_false_when_process_exits_while_waiting(monkeypatch):
    monkeypatch.setattr(launcher, "_health_ok", Mock(return_value=False))
    monkeypatch.setattr(launcher.time, "sleep", Mock())
    proc = FakeProc(None, 3)  # alive on first poll, exited on second
    assert launcher.wait_for_health(proc, 8501, timeout=10.0, interval=0.01) is False
    launcher.time.sleep.assert_called_once_with(0.01)


def test_wait_for_health_times_out_when_never_healthy():
    proc = FakeProc(None, None, None)  # keeps running
    started = time.monotonic()
    assert launcher.wait_for_health(proc, _free_port(), timeout=0.2, interval=0.05) is False
    elapsed = time.monotonic() - started
    assert 0.15 <= elapsed < 5.0


def test_stop_process_none_is_noop():
    launcher._stop_process(None)  # must not raise


def test_stop_process_already_exited_is_noop():
    proc = StopFake(poll_value=0)
    launcher._stop_process(proc)
    assert proc.terminated == 0
    assert proc.killed == 0
    assert proc.waits == []


def test_stop_process_terminates_and_waits():
    proc = StopFake(poll_value=None)
    launcher._stop_process(proc, timeout=7.0)
    assert proc.terminated == 1
    assert proc.killed == 0
    assert proc.waits == [7.0]


def test_stop_process_kills_after_terminate_timeout():
    proc = StopFake(
        poll_value=None,
        wait_raises=[subprocess.TimeoutExpired(cmd="streamlit", timeout=3.0), None],
    )
    launcher._stop_process(proc, timeout=3.0)
    assert proc.terminated == 1
    assert proc.killed == 1
    assert proc.waits == [3.0, 5]


def test_stop_process_tolerates_terminate_oserror():
    proc = StopFake(poll_value=None, terminate_raises=True)
    launcher._stop_process(proc, timeout=2.0)
    assert proc.terminated == 1
    assert proc.killed == 0
    assert proc.waits == [2.0]  # still waits for a natural exit


def test_stop_process_terminates_real_subprocess():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        started = time.monotonic()
        launcher._stop_process(proc, timeout=10.0)
        elapsed = time.monotonic() - started
        assert proc.poll() is not None
        assert elapsed < 10.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_spawn_streamlit_starts_process_with_expected_arguments(monkeypatch, tmp_path):
    root = tmp_path / "install"
    port = _free_port()
    spawned = object()
    popen = Mock(return_value=spawned)
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)

    result = launcher._spawn_streamlit(root, port)

    assert result is spawned
    args, kwargs = popen.call_args
    assert args == (launcher.streamlit_command(root, port),)
    assert kwargs["cwd"] == str(root)
    env = kwargs["env"]
    assert env["RANKWATCH_LAUNCHED_BY"] == "launcher"
    assert env["RANKWATCH_PORT"] == str(port)
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(root / "src")


def test_spawn_streamlit_waits_until_port_is_released(monkeypatch, tmp_path):
    fake_time = FakeTime(start=1000.0, step=0.1)
    monkeypatch.setattr(launcher, "time", fake_time)
    in_use = Mock(side_effect=[True, False, False])
    monkeypatch.setattr(launcher, "_port_in_use", in_use)
    popen = Mock(return_value=object())
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)

    launcher._spawn_streamlit(tmp_path / "root", 8765)

    assert fake_time.sleeps == [0.2]  # one 0.2s retry before the port was free
    popen.assert_called_once()


def test_spawn_streamlit_raises_when_port_stays_occupied(monkeypatch, tmp_path):
    fake_time = FakeTime(start=1000.0, step=1.0)
    monkeypatch.setattr(launcher, "time", fake_time)
    in_use = Mock(return_value=True)
    monkeypatch.setattr(launcher, "_port_in_use", in_use)
    popen = Mock(return_value=object())
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)

    with pytest.raises(launcher.LauncherError, match="端口 8765 已被占用"):
        launcher._spawn_streamlit(tmp_path / "root", 8765)

    popen.assert_not_called()
    assert in_use.call_count >= 2  # waited, then re-checked before giving up


def test_spawn_streamlit_raises_when_real_port_is_occupied(monkeypatch, tmp_path):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    # Deep backlog: the probe opens several connections while the retry loop runs.
    sock.listen(64)
    port = int(sock.getsockname()[1])
    # Real _port_in_use (real socket connection) with a fake clock so the 4s
    # retry window elapses instantly instead of slowing the suite down.
    fake_time = FakeTime(start=1000.0, step=1.0)
    monkeypatch.setattr(launcher, "time", fake_time)
    popen = Mock(side_effect=AssertionError("Popen must not be called while the port is busy"))
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    root = tmp_path / "root"
    root.mkdir()
    try:
        with pytest.raises(launcher.LauncherError, match=f"端口 {port} 已被占用"):
            launcher._spawn_streamlit(root, port)
    finally:
        sock.close()
    popen.assert_not_called()


def test_launch_healthy_returns_process_when_health_passes(monkeypatch, tmp_path):
    proc = object()
    spawn = Mock(return_value=proc)
    wait = Mock(return_value=True)
    stop = Mock()
    monkeypatch.setattr(launcher, "_spawn_streamlit", spawn)
    monkeypatch.setattr(launcher, "wait_for_health", wait)
    monkeypatch.setattr(launcher, "_stop_process", stop)
    root = tmp_path / "root"

    result = launcher.launch_healthy(root, 8765, timeout=12.5)

    assert result is proc
    spawn.assert_called_once_with(root, 8765)
    wait.assert_called_once_with(proc, 8765, timeout=12.5)
    stop.assert_not_called()


def test_launch_healthy_stops_process_and_returns_none_on_unhealthy(monkeypatch, tmp_path):
    proc = object()
    monkeypatch.setattr(launcher, "_spawn_streamlit", Mock(return_value=proc))
    monkeypatch.setattr(launcher, "wait_for_health", Mock(return_value=False))
    stop = Mock()
    monkeypatch.setattr(launcher, "_stop_process", stop)

    assert launcher.launch_healthy(tmp_path / "root", 8765) is None
    stop.assert_called_once_with(proc)


def test_launch_healthy_default_timeout_is_startup_timeout(monkeypatch, tmp_path):
    proc = object()
    monkeypatch.setattr(launcher, "_spawn_streamlit", Mock(return_value=proc))
    wait = Mock(return_value=True)
    monkeypatch.setattr(launcher, "wait_for_health", wait)

    launcher.launch_healthy(tmp_path / "root", 8765)

    wait.assert_called_once_with(proc, 8765, timeout=launcher.STARTUP_TIMEOUT)


# ---------------------------------------------------------------------------
# 4. run_preflight
# ---------------------------------------------------------------------------


def test_run_preflight_invokes_reclassify_with_child_env(monkeypatch, tmp_path):
    root = tmp_path / "root"
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="preflight ok\n", stderr="")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)

    ok, output = launcher.run_preflight(root, timeout=7.0)

    assert ok is True
    assert output == "preflight ok"
    assert captured["cmd"] == [
        sys.executable,
        "-m",
        "rankwatch.cli",
        "reclassify",
        "--if-version-changed",
        "--json",
    ]
    kwargs = captured["kwargs"]
    assert kwargs["cwd"] == str(root)
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["timeout"] == 7.0
    env = kwargs["env"]
    assert "RANKWATCH_LAUNCHED_BY" not in env  # child must not think it is the app
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(root / "src")
    assert env["RANKWATCH_PORT"] == "8501"


def test_run_preflight_merges_stdout_and_stderr(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="out line\n", stderr="err line\n")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root")
    assert ok is True
    # stdout and stderr are joined with one newline; stdout already ends in one.
    assert output == "out line\n\nerr line"


def test_run_preflight_handles_missing_streams(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=None, stderr=None)

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root")
    assert ok is True
    assert output == ""


def test_run_preflight_reports_failure_with_output(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 3, stdout="partial", stderr="fatal detail")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root")
    assert ok is False
    assert output == "partial\nfatal detail"


def test_run_preflight_truncates_long_output_to_tail(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="x" * 5000, stderr="")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root")
    assert ok is True
    assert len(output) == 3000
    assert output == "x" * 3000


@pytest.mark.parametrize("timeout", [7.0, 180.0])
def test_run_preflight_reports_timeout(monkeypatch, tmp_path, timeout):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root", timeout=timeout)
    assert ok is False
    assert output == f"预检超时（{timeout:.0f}s）"


def test_run_preflight_reports_oserror(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        raise OSError("cannot execute python")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    ok, output = launcher.run_preflight(tmp_path / "root")
    assert ok is False
    assert output == "无法启动预检：cannot execute python"


def test_run_preflight_reads_port_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("RANKWATCH_PORT", "9123")
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    launcher.run_preflight(tmp_path / "root")
    assert captured["env"]["RANKWATCH_PORT"] == "9123"


# ---------------------------------------------------------------------------
# 5. _rollback_reason_summary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "未知错误"),
        ("   \n\t  ", "未知错误"),
        ("a\n\t b   c", "a b c"),
        ("  leading and trailing  ", "leading and trailing"),
        ("single", "single"),
    ],
)
def test_rollback_reason_summary_normalises(raw, expected):
    assert launcher._rollback_reason_summary(raw) == expected


def test_rollback_reason_summary_truncates_to_400_chars():
    summary = launcher._rollback_reason_summary("  " + "a " * 300 + "TAIL")
    assert len(summary) == 400
    assert summary.endswith("TAIL")


def test_rollback_reason_summary_keeps_last_400_of_long_line():
    raw = "BEGIN " + "y" * 500
    assert launcher._rollback_reason_summary(raw) == "y" * 400


# ---------------------------------------------------------------------------
# 6. prepare_startup_update
# ---------------------------------------------------------------------------


def _fake_check(**overrides):
    values = {
        "state": "up_to_date",
        "available": False,
        "needs_runtime": False,
        "latest_version": "0.3.0",
        "error": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _prepare_patches(monkeypatch, tmp_path, **overrides):
    """Patch updater collaborators used by prepare_startup_update; return mocks."""

    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    m = SimpleNamespace(root=root)
    defaults = {
        "get_pending": None,
        "read_local_version": "0.2.0",
        "discard_pending": lambda *a, **k: None,
        "apply_staged": None,  # set below
        "load_update_config": {"auto_check": True, "manifest_url": ""},
        "perform_check": None,
        "stage_update": None,
    }
    values = dict(defaults)
    values.update(overrides)

    m.get_pending = Mock(return_value=values["get_pending"])
    m.read_local_version = Mock(
        side_effect=values["read_local_version"]
        if isinstance(values["read_local_version"], BaseException)
        else None,
        return_value=None
        if isinstance(values["read_local_version"], BaseException)
        else values["read_local_version"],
    )
    m.discard_pending = Mock(side_effect=values["discard_pending"])
    m.apply_staged = Mock(
        return_value={"ok": True, "version": "0.3.0", "needs_runtime": False}
    )
    if isinstance(values["apply_staged"], BaseException):
        m.apply_staged = Mock(side_effect=values["apply_staged"])
    elif values["apply_staged"] is not None:
        m.apply_staged = Mock(return_value=values["apply_staged"])
    m.load_update_config = Mock(return_value=values["load_update_config"])
    m.perform_check = Mock(return_value=values["perform_check"])
    m.stage_update = Mock(
        return_value={"ok": True, "version": "0.3.0", "needs_runtime": False}
    )
    if isinstance(values["stage_update"], BaseException):
        m.stage_update = Mock(side_effect=values["stage_update"])

    monkeypatch.setattr(launcher.updater, "get_pending", m.get_pending)
    monkeypatch.setattr(launcher.updater, "discard_pending", m.discard_pending)
    monkeypatch.setattr(launcher.updater, "read_local_version", m.read_local_version)
    monkeypatch.setattr(launcher.updater, "apply_staged", m.apply_staged)
    monkeypatch.setattr(launcher.updater, "load_update_config", m.load_update_config)
    monkeypatch.setattr(launcher.updater, "perform_check", m.perform_check)
    monkeypatch.setattr(launcher.updater, "stage_update", m.stage_update)
    return m


def test_prepare_installs_newer_pending_update(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"schema": 1, "version": "0.3.0"},
        read_local_version="0.2.0",
        apply_staged={"ok": True, "version": "0.3.0", "needs_runtime": False},
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {
        "action": "applied",
        "source": "pending",
        "version": "0.3.0",
        "needs_runtime": False,
    }
    m.apply_staged.assert_called_once_with(m.root)
    m.discard_pending.assert_not_called()
    m.perform_check.assert_not_called()  # pending wins; no network needed
    m.stage_update.assert_not_called()


def test_prepare_installs_pending_with_runtime(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": "0.3.0"},
        read_local_version="0.2.0",
        apply_staged={"ok": True, "version": "0.3.0", "needs_runtime": True},
    )
    result = launcher.prepare_startup_update(m.root)
    assert result["action"] == "applied"
    assert result["source"] == "pending"
    assert result["needs_runtime"] is True


def test_prepare_discards_stale_pending_and_skips_network_when_disallowed(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": "0.2.0"},
        read_local_version="0.3.0",
    )
    result = launcher.prepare_startup_update(m.root, allow_network=False)
    assert result == {"action": "none"}
    m.discard_pending.assert_called_once_with(m.root)
    m.apply_staged.assert_not_called()
    m.load_update_config.assert_not_called()
    m.perform_check.assert_not_called()


def test_prepare_discards_pending_equal_to_current(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": "0.3.0"},
        read_local_version="0.3.0",
    )
    result = launcher.prepare_startup_update(m.root, allow_network=False)
    assert result == {"action": "none"}
    m.discard_pending.assert_called_once_with(m.root)
    m.apply_staged.assert_not_called()


def test_prepare_discards_pending_without_version(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": ""},
        read_local_version="0.2.0",
    )
    result = launcher.prepare_startup_update(m.root, allow_network=False)
    assert result == {"action": "none"}
    m.discard_pending.assert_called_once_with(m.root)
    m.apply_staged.assert_not_called()


def test_prepare_pending_apply_failure_discards_and_reports(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": "0.3.0"},
        read_local_version="0.2.0",
        apply_staged=updater.UpdateError("swap failed"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {"action": "failed", "source": "pending", "error": "swap failed"}
    m.discard_pending.assert_called_once_with(m.root)
    m.perform_check.assert_not_called()  # never falls through to auto-update
    assert "swap failed" in (m.root / ".update" / "launcher.log").read_text(
        encoding="utf-8"
    )


def test_prepare_pending_read_version_failure_discards_and_reports(monkeypatch, tmp_path):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending={"version": "0.3.0"},
        read_local_version=updater.UpdateError("VERSION is missing"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result["action"] == "failed"
    assert result["source"] == "pending"
    assert "VERSION is missing" in result["error"]
    m.discard_pending.assert_called_once_with(m.root)
    m.apply_staged.assert_not_called()


def test_prepare_no_pending_and_network_disallowed_skips_config(monkeypatch, tmp_path):
    m = _prepare_patches(monkeypatch, tmp_path, get_pending=None)
    result = launcher.prepare_startup_update(m.root, allow_network=False)
    assert result == {"action": "none"}
    m.load_update_config.assert_not_called()
    m.perform_check.assert_not_called()
    m.stage_update.assert_not_called()


@pytest.mark.parametrize(
    "config",
    [
        {"auto_check": False, "manifest_url": "https://updates.example.com/manifest.json"},
        {"auto_check": True, "manifest_url": ""},
        {"auto_check": False, "manifest_url": ""},
    ],
)
def test_prepare_auto_update_disabled_or_unconfigured(monkeypatch, tmp_path, config):
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config=config,
        perform_check=_fake_check(state="up_to_date"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {"action": "none"}
    m.perform_check.assert_not_called()
    m.stage_update.assert_not_called()


def test_prepare_auto_update_app_only_downloads_applies(monkeypatch, tmp_path):
    check = _fake_check(state="available", available=True, needs_runtime=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
        apply_staged={"ok": True, "version": "0.3.0", "needs_runtime": False},
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {
        "action": "applied",
        "source": "auto",
        "version": "0.3.0",
        "needs_runtime": False,
    }
    m.perform_check.assert_called_once_with(m.root)
    m.stage_update.assert_called_once_with(m.root, check=check)
    m.apply_staged.assert_called_once_with(m.root)


def test_prepare_auto_update_requiring_runtime_is_manual(monkeypatch, tmp_path):
    check = _fake_check(state="available", available=True, needs_runtime=True)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {
        "action": "manual_required",
        "reason": "runtime",
        "version": "0.3.0",
    }
    m.stage_update.assert_not_called()
    m.apply_staged.assert_not_called()


def test_prepare_auto_update_requiring_full_package_is_manual(monkeypatch, tmp_path):
    check = _fake_check(state="requires_full_package", available=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {
        "action": "manual_required",
        "reason": "full",
        "version": "0.3.0",
    }
    m.stage_update.assert_not_called()
    m.apply_staged.assert_not_called()


def test_prepare_auto_update_check_error_is_reported(monkeypatch, tmp_path):
    check = _fake_check(state="error", error="network unreachable")
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {"action": "check_error", "error": "network unreachable"}
    m.stage_update.assert_not_called()
    m.apply_staged.assert_not_called()
    assert "network unreachable" in (m.root / ".update" / "launcher.log").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("state", ["up_to_date", "not_configured", "unknown"])
def test_prepare_auto_update_no_action_for_non_available_states(monkeypatch, tmp_path, state):
    check = _fake_check(state=state, available=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {"action": "none", "state": state}
    m.stage_update.assert_not_called()
    m.apply_staged.assert_not_called()


def test_prepare_auto_update_stage_failure_reports_failed(monkeypatch, tmp_path):
    check = _fake_check(state="available", available=True, needs_runtime=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
        stage_update=updater.UpdateError("SHA-256 校验失败"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {
        "action": "failed",
        "source": "auto",
        "error": "SHA-256 校验失败",
    }
    m.stage_update.assert_called_once_with(m.root, check=check)
    m.apply_staged.assert_not_called()
    assert "SHA-256" in (m.root / ".update" / "launcher.log").read_text(encoding="utf-8")


def test_prepare_auto_update_apply_failure_reports_failed(monkeypatch, tmp_path):
    check = _fake_check(state="available", available=True, needs_runtime=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
        apply_staged=updater.UpdateError("预检失败"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result == {"action": "failed", "source": "auto", "error": "预检失败"}
    m.stage_update.assert_called_once_with(m.root, check=check)
    m.apply_staged.assert_called_once_with(m.root)


def test_prepare_auto_update_stage_without_runtime_does_not_apply(monkeypatch, tmp_path):
    """When stage reports an unexpected runtime requirement it is not auto-applied."""

    check = _fake_check(state="available", available=True, needs_runtime=False)
    m = _prepare_patches(
        monkeypatch,
        tmp_path,
        get_pending=None,
        load_update_config={
            "auto_check": True,
            "manifest_url": "https://updates.example.com/stable/manifest.json",
        },
        perform_check=check,
        stage_update=updater.UpdateError("runtime missing"),
    )
    result = launcher.prepare_startup_update(m.root)
    assert result["action"] == "failed"
    m.apply_staged.assert_not_called()


# ---------------------------------------------------------------------------
# 7. _preflight_after_apply and _recover_after_launch_failure
# ---------------------------------------------------------------------------


def test_preflight_after_apply_passes_without_rollback(monkeypatch, tmp_path):
    root = tmp_path / "root"
    run = Mock(return_value=(True, "ok output"))
    rollback = Mock()
    monkeypatch.setattr(launcher, "run_preflight", run)
    monkeypatch.setattr(launcher.updater, "rollback", rollback)

    ok, output = launcher._preflight_after_apply(root)

    assert ok is True
    assert output == "ok output"
    run.assert_called_once_with(root)
    rollback.assert_not_called()


def test_preflight_after_apply_rolls_back_on_failure(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setattr(
        launcher, "run_preflight", Mock(return_value=(False, "Traceback:  boom\n in cli "))
    )
    rollback = Mock(return_value={"ok": True, "rolled_back": True})
    monkeypatch.setattr(launcher.updater, "rollback", rollback)

    ok, reason = launcher._preflight_after_apply(root)

    assert ok is False
    assert reason == "新版本预检失败：Traceback: boom in cli"
    rollback.assert_called_once_with(root, reason=reason)
    log = (root / ".update" / "launcher.log").read_text(encoding="utf-8")
    assert "新版本预检失败" in log


def test_preflight_after_apply_reports_rollback_failure(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setattr(launcher, "run_preflight", Mock(return_value=(False, "boom")))
    rollback = Mock(side_effect=updater.ApplyBlocked("回滚被阻止"))
    monkeypatch.setattr(launcher.updater, "rollback", rollback)

    ok, reason = launcher._preflight_after_apply(root)

    assert ok is False
    assert reason == "新版本预检失败：boom；回滚失败：回滚被阻止"
    rollback.assert_called_once_with(root, reason="新版本预检失败：boom")
    log = (root / ".update" / "launcher.log").read_text(encoding="utf-8")
    assert "预检失败后的回滚未完成" in log


def test_preflight_after_apply_summarises_empty_failure_output(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setattr(launcher, "run_preflight", Mock(return_value=(False, "   \n ")))
    rollback = Mock(return_value={"ok": True})
    monkeypatch.setattr(launcher.updater, "rollback", rollback)

    ok, reason = launcher._preflight_after_apply(root)
    assert ok is False
    assert reason == "新版本预检失败：未知错误"


def test_recover_after_launch_failure_rolls_back_then_relaunches(monkeypatch, tmp_path):
    root = tmp_path / "root"
    recovered = object()
    rollback = Mock(return_value={"ok": True, "rolled_back": True})
    launch = Mock(return_value=recovered)
    monkeypatch.setattr(launcher.updater, "rollback", rollback)
    monkeypatch.setattr(launcher, "launch_healthy", launch)

    result = launcher._recover_after_launch_failure(root, 8765)

    assert result is recovered
    rollback.assert_called_once_with(root, reason="新版本启动失败（健康检查未通过）")
    launch.assert_called_once_with(root, 8765)
    log = (root / ".update" / "launcher.log").read_text(encoding="utf-8")
    assert "新版本启动失败（健康检查未通过）" in log


def test_recover_after_launch_failure_returns_none_when_rollback_fails(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setattr(
        launcher.updater, "rollback", Mock(side_effect=RuntimeError("snapshot missing"))
    )
    launch = Mock(return_value=object())
    monkeypatch.setattr(launcher, "launch_healthy", launch)

    assert launcher._recover_after_launch_failure(root, 8765) is None
    launch.assert_not_called()
    log = (root / ".update" / "launcher.log").read_text(encoding="utf-8")
    assert "启动失败后的回滚未完成" in log


def test_recover_after_launch_failure_propagates_relaunch_result(monkeypatch, tmp_path):
    root = tmp_path / "root"
    monkeypatch.setattr(launcher.updater, "rollback", Mock(return_value={"ok": True}))
    monkeypatch.setattr(launcher, "launch_healthy", Mock(return_value=None))
    assert launcher._recover_after_launch_failure(root, 8765) is None


# ---------------------------------------------------------------------------
# 8. _supervise: restart-and-update supervision
# ---------------------------------------------------------------------------


@pytest.fixture
def sv(monkeypatch, tmp_path):
    """Patch every collaborator of _supervise with recording mocks."""

    root = tmp_path / "root"
    root.mkdir()
    m = SimpleNamespace(root=root, port=8765)

    m.sleep = Mock()
    monkeypatch.setattr(launcher.time, "sleep", m.sleep)
    m.log = Mock()
    monkeypatch.setattr(launcher, "_log", m.log)

    m.read_restart_request = Mock(return_value=None)
    m.worker_alive = Mock(return_value=False)
    m.get_pending = Mock(return_value=None)
    m.clear_restart_request = Mock()
    m.discard_pending = Mock()
    m.read_local_version = Mock(return_value="0.2.0")
    m.apply_staged = Mock(
        return_value={"ok": True, "version": "0.3.0", "needs_runtime": False}
    )
    for name in (
        "read_restart_request",
        "worker_alive",
        "get_pending",
        "clear_restart_request",
        "discard_pending",
        "read_local_version",
        "apply_staged",
    ):
        monkeypatch.setattr(launcher.updater, name, getattr(m, name))

    m.stop = Mock()
    monkeypatch.setattr(launcher, "_stop_process", m.stop)
    m.launch = Mock(return_value=None)
    monkeypatch.setattr(launcher, "launch_healthy", m.launch)
    m.preflight = Mock(return_value=(True, "ok"))
    monkeypatch.setattr(launcher, "_preflight_after_apply", m.preflight)
    m.recover = Mock(return_value=None)
    monkeypatch.setattr(launcher, "_recover_after_launch_failure", m.recover)
    m.browser = Mock()
    monkeypatch.setattr(launcher.webbrowser, "open", m.browser)
    return m


REQ = {"requested_at": "2026-01-01T00:00:00+08:00", "version": "0.3.0"}


def test_supervise_returns_zero_when_process_exits_cleanly(sv):
    proc = FakeProc(0)
    assert launcher._supervise(sv.root, proc, sv.port, open_browser=False) == 0
    sv.sleep.assert_not_called()
    sv.read_restart_request.assert_not_called()
    assert any("退出码 0" in call.args[1] for call in sv.log.call_args_list)


def test_supervise_propagates_nonzero_exit_code(sv):
    proc = FakeProc(5)
    assert launcher._supervise(sv.root, proc, sv.port, open_browser=False) == 5
    assert any("退出码 5" in call.args[1] for call in sv.log.call_args_list)
    sv.browser.assert_not_called()


def test_supervise_polls_restart_request_until_process_exits(sv):
    proc = FakeProc(None, None, 7)
    rc = launcher._supervise(sv.root, proc, sv.port, open_browser=False)
    assert rc == 7
    assert [call.args[0] for call in sv.sleep.call_args_list] == [
        launcher.RESTART_POLL_SECONDS,
        launcher.RESTART_POLL_SECONDS,
    ]
    assert sv.read_restart_request.call_count == 2
    sv.apply_staged.assert_not_called()


def test_supervise_waits_for_running_worker_before_restart(sv):
    sv.read_restart_request.return_value = REQ
    sv.worker_alive.return_value = True
    sv.get_pending.return_value = {"version": "0.3.0"}
    proc = FakeProc(None, None, 0)

    assert launcher._supervise(sv.root, proc, sv.port, open_browser=True) == 0

    assert [call.args[0] for call in sv.sleep.call_args_list] == [1.0, 1.0]
    sv.clear_restart_request.assert_not_called()
    sv.discard_pending.assert_not_called()
    sv.stop.assert_not_called()
    sv.apply_staged.assert_not_called()
    sv.launch.assert_not_called()
    sv.browser.assert_not_called()


def test_supervise_ignores_restart_without_pending(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = None
    proc = FakeProc(None, None, 0)

    assert launcher._supervise(sv.root, proc, sv.port, open_browser=True) == 0

    assert sv.clear_restart_request.call_count == 2
    sv.clear_restart_request.assert_called_with(sv.root)
    sv.stop.assert_not_called()
    sv.apply_staged.assert_not_called()
    sv.launch.assert_not_called()
    sv.browser.assert_not_called()
    assert any("没有待安装的更新" in call.args[1] for call in sv.log.call_args_list)


def test_supervise_discards_pending_not_newer_than_current(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.read_local_version.return_value = "0.3.0"
    proc = FakeProc(None, None, 0)

    assert launcher._supervise(sv.root, proc, sv.port, open_browser=True) == 0

    assert sv.discard_pending.call_count == 2
    sv.discard_pending.assert_called_with(sv.root)
    sv.clear_restart_request.assert_called_with(sv.root)
    sv.stop.assert_not_called()
    sv.apply_staged.assert_not_called()
    sv.launch.assert_not_called()


def test_supervise_discards_pending_with_invalid_local_version(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.read_local_version.side_effect = updater.UpdateError("bad VERSION")
    proc = FakeProc(None, None, 0)

    assert launcher._supervise(sv.root, proc, sv.port, open_browser=False) == 0

    assert sv.discard_pending.call_count == 2
    sv.apply_staged.assert_not_called()
    sv.stop.assert_not_called()


def test_supervise_discards_pending_with_invalid_target_version(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "not-a-version"}
    proc = FakeProc(None, None, 0)

    assert launcher._supervise(sv.root, proc, sv.port, open_browser=False) == 0
    assert sv.discard_pending.call_count == 2
    sv.apply_staged.assert_not_called()


@pytest.mark.parametrize("open_browser", [True, False])
def test_supervise_applies_pending_update_and_replaces_process(sv, open_browser):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    old_proc = FakeProc(None)
    new_proc = FakeProc(0)
    sv.launch.return_value = new_proc

    rc = launcher._supervise(sv.root, old_proc, sv.port, open_browser=open_browser)

    assert rc == 0
    sv.clear_restart_request.assert_called_once_with(sv.root)
    sv.stop.assert_called_once_with(old_proc)
    sv.apply_staged.assert_called_once_with(sv.root)
    sv.preflight.assert_called_once_with(sv.root)
    sv.launch.assert_called_once_with(sv.root, sv.port)
    sv.recover.assert_not_called()
    if open_browser:
        sv.browser.assert_called_once_with(f"http://127.0.0.1:{sv.port}")
    else:
        sv.browser.assert_not_called()
    messages = [call.args[1] for call in sv.log.call_args_list]
    assert any("收到重启更新请求" in msg for msg in messages)
    assert any("更新已应用" in msg for msg in messages)
    assert any("更新完成" in msg for msg in messages)


def test_supervise_restarts_same_version_when_apply_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.apply_staged.side_effect = updater.UpdateError("failed to swap files")
    old_proc = FakeProc(None)
    replacement = FakeProc(0)
    sv.launch.return_value = replacement

    rc = launcher._supervise(sv.root, old_proc, sv.port, open_browser=True)

    assert rc == 0
    sv.stop.assert_called_once_with(old_proc)
    sv.apply_staged.assert_called_once_with(sv.root)
    sv.preflight.assert_not_called()
    sv.launch.assert_called_once_with(sv.root, sv.port)
    sv.recover.assert_not_called()
    sv.browser.assert_not_called()  # a failed update must not re-open the UI
    sv.discard_pending.assert_not_called()
    messages = [call.args[1] for call in sv.log.call_args_list]
    assert any("failed to swap files" in msg for msg in messages)


def test_supervise_returns_one_when_relaunch_after_apply_failure_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.apply_staged.side_effect = updater.UpdateError("failed to swap files")
    sv.launch.return_value = None

    rc = launcher._supervise(sv.root, FakeProc(None), sv.port, open_browser=True)

    assert rc == 1
    sv.preflight.assert_not_called()
    sv.recover.assert_not_called()
    sv.browser.assert_not_called()


def test_supervise_restarts_old_version_when_preflight_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.preflight.return_value = (False, "新版本预检失败：import error")
    old_proc = FakeProc(None)
    replacement = FakeProc(0)
    sv.launch.return_value = replacement

    rc = launcher._supervise(sv.root, old_proc, sv.port, open_browser=True)

    assert rc == 0
    sv.apply_staged.assert_called_once_with(sv.root)
    sv.preflight.assert_called_once_with(sv.root)
    sv.launch.assert_called_once_with(sv.root, sv.port)
    sv.recover.assert_not_called()  # preflight handler already rolled back
    sv.browser.assert_not_called()
    messages = [call.args[1] for call in sv.log.call_args_list]
    assert any("预检未通过" in msg for msg in messages)


def test_supervise_returns_one_when_relaunch_after_preflight_failure_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.preflight.return_value = (False, "新版本预检失败：import error")
    sv.launch.return_value = None

    rc = launcher._supervise(sv.root, FakeProc(None), sv.port, open_browser=True)

    assert rc == 1
    sv.recover.assert_not_called()
    sv.browser.assert_not_called()


def test_supervise_recovers_old_version_when_new_launch_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    old_proc = FakeProc(None)
    recovered = FakeProc(0)
    sv.launch.return_value = None  # the new version fails its health check
    sv.recover.return_value = recovered

    rc = launcher._supervise(sv.root, old_proc, sv.port, open_browser=True)

    assert rc == 0
    # _recover_after_launch_failure performs the second launch itself (it is
    # mocked here), so _supervise calls launch_healthy only for the new version.
    sv.launch.assert_called_once_with(sv.root, sv.port)
    sv.recover.assert_called_once_with(sv.root, sv.port)
    sv.stop.assert_called_once_with(old_proc)  # the failed new process never ran
    sv.browser.assert_called_once_with(f"http://127.0.0.1:{sv.port}")
    messages = [call.args[1] for call in sv.log.call_args_list]
    assert not any("更新完成" in msg for msg in messages)


def test_supervise_returns_one_when_recovery_after_launch_failure_fails(sv):
    sv.read_restart_request.return_value = REQ
    sv.get_pending.return_value = {"version": "0.3.0"}
    sv.launch.return_value = None
    sv.recover.return_value = None

    rc = launcher._supervise(sv.root, FakeProc(None), sv.port, open_browser=True)

    assert rc == 1
    sv.recover.assert_called_once_with(sv.root, sv.port)
    sv.browser.assert_not_called()


# ---------------------------------------------------------------------------
# 9. main
# ---------------------------------------------------------------------------


def _setup_main(
    monkeypatch,
    tmp_path,
    *,
    event=None,
    launch_result="proc",
    launch_raises=None,
    preflight_result=(True, "ok"),
    recover_result="recovered",
    supervise_result=0,
    supervise_raises=None,
    ensure_raises=None,
):
    """Patch the collaborators of launcher.main and return them as a namespace."""

    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    (root / "VERSION").write_text("0.3.0\n", encoding="utf-8")
    m = SimpleNamespace(root=root, port=8765, proc=object(), recovered=object())
    monkeypatch.setattr(launcher.updater, "get_root", lambda: root)
    m.ensure = Mock(side_effect=ensure_raises) if ensure_raises else Mock(return_value=None)
    monkeypatch.setattr(launcher.updater, "ensure_installed_state", m.ensure)
    m.browser = Mock()
    monkeypatch.setattr(launcher.webbrowser, "open", m.browser)
    m.prepare = Mock(return_value=event if event is not None else {"action": "none"})
    monkeypatch.setattr(launcher, "prepare_startup_update", m.prepare)
    m.preflight = Mock(return_value=preflight_result)
    monkeypatch.setattr(launcher, "_preflight_after_apply", m.preflight)
    if launch_raises is not None:
        m.launch = Mock(side_effect=launch_raises)
    else:
        m.launch = Mock(return_value=m.proc if launch_result == "proc" else None)
    monkeypatch.setattr(launcher, "launch_healthy", m.launch)
    m.recover = Mock(return_value=m.recovered if recover_result == "recovered" else None)
    monkeypatch.setattr(launcher, "_recover_after_launch_failure", m.recover)
    if supervise_raises is not None:
        m.supervise = Mock(side_effect=supervise_raises)
    else:
        m.supervise = Mock(return_value=supervise_result)
    monkeypatch.setattr(launcher, "_supervise", m.supervise)
    m.stop = Mock()
    monkeypatch.setattr(launcher, "_stop_process", m.stop)
    return m


def _lock_path(m) -> Path:
    return m.root / ".update" / "launcher.lock"


def _assert_lock_released(m) -> None:
    lock = launcher.SingleInstanceLock(_lock_path(m))
    assert lock.acquire() is True
    lock.release()


def test_main_launches_supervises_and_releases_lock(monkeypatch, tmp_path, capsys):
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.ensure.assert_called_once_with(m.root)
    m.prepare.assert_called_once_with(m.root)
    m.preflight.assert_not_called()
    m.launch.assert_called_once_with(m.root, 8765)
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    m.stop.assert_called_once_with(m.proc)
    m.recover.assert_not_called()
    m.browser.assert_not_called()
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8765" in out
    assert "就绪" in out
    assert (m.root / ".update" / "launcher.log").is_file()
    assert "Serving at http://127.0.0.1:8765" in (
        m.root / ".update" / "launcher.log"
    ).read_text(encoding="utf-8")
    _assert_lock_released(m)


def test_main_opens_browser_when_allowed(monkeypatch, tmp_path):
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(["--port", "8765"])

    assert rc == 0
    m.browser.assert_called_once_with("http://127.0.0.1:8765")
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=True)
    _assert_lock_released(m)


def test_main_no_update_skips_prepare_and_preflight(monkeypatch, tmp_path):
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(["--no-update", "--no-browser", "--port", "8765"])

    assert rc == 0
    m.prepare.assert_not_called()
    m.preflight.assert_not_called()
    m.launch.assert_called_once_with(m.root, 8765)
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    _assert_lock_released(m)


@pytest.mark.parametrize(
    ("env_port", "args", "expected_port"),
    [
        ("9123", ["--no-browser", "--no-update"], 9123),
        ("9123", ["--no-browser", "--no-update", "--port", "8765"], 8765),
        (None, ["--no-browser", "--no-update"], 8501),
        (None, ["--no-browser", "--no-update", "--port", "8765"], 8765),
    ],
)
def test_main_resolves_port_from_cli_and_environment(
    monkeypatch, tmp_path, env_port, args, expected_port
):
    if env_port is not None:
        monkeypatch.setenv("RANKWATCH_PORT", env_port)
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(args)

    assert rc == 0
    m.launch.assert_called_once_with(m.root, expected_port)
    m.supervise.assert_called_once_with(
        m.root, m.proc, expected_port, open_browser=False
    )
    _assert_lock_released(m)


def test_main_applied_update_runs_preflight_then_supervises(monkeypatch, tmp_path):
    m = _setup_main(
        monkeypatch,
        tmp_path,
        event={"action": "applied", "source": "auto", "version": "0.3.0"},
        preflight_result=(True, "ok"),
    )

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.prepare.assert_called_once_with(m.root)
    m.preflight.assert_called_once_with(m.root)
    m.launch.assert_called_once_with(m.root, 8765)
    m.recover.assert_not_called()
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    m.stop.assert_called_once_with(m.proc)
    _assert_lock_released(m)


def test_main_applied_update_with_failed_preflight_still_launches_current_app(
    monkeypatch, tmp_path
):
    m = _setup_main(
        monkeypatch,
        tmp_path,
        event={"action": "applied", "source": "auto", "version": "0.3.0"},
        preflight_result=(False, "新版本预检失败：boom"),
    )

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.preflight.assert_called_once_with(m.root)  # handler performed rollback
    m.launch.assert_called_once_with(m.root, 8765)  # preflight failure is not launch failure
    m.recover.assert_not_called()
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    _assert_lock_released(m)


def test_main_applied_update_recovers_when_launch_fails(monkeypatch, tmp_path):
    m = _setup_main(
        monkeypatch,
        tmp_path,
        event={"action": "applied", "source": "auto", "version": "0.3.0"},
        launch_result=None,
        recover_result="recovered",
    )

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.preflight.assert_called_once_with(m.root)
    m.launch.assert_called_once_with(m.root, 8765)
    m.recover.assert_called_once_with(m.root, 8765)
    m.supervise.assert_called_once_with(m.root, m.recovered, 8765, open_browser=False)
    m.stop.assert_called_once_with(m.recovered)
    _assert_lock_released(m)


def test_main_applied_update_returns_one_when_recovery_fails(monkeypatch, tmp_path):
    m = _setup_main(
        monkeypatch,
        tmp_path,
        event={"action": "applied", "source": "auto", "version": "0.3.0"},
        launch_result=None,
        recover_result=None,
    )

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 1
    m.recover.assert_called_once_with(m.root, 8765)
    m.supervise.assert_not_called()
    m.stop.assert_called_once_with(None)
    _assert_lock_released(m)


def test_main_launch_failure_without_update_returns_one(monkeypatch, tmp_path, capsys):
    m = _setup_main(monkeypatch, tmp_path, launch_result=None)

    rc = launcher.main(["--port", "8765"])

    assert rc == 1
    m.recover.assert_not_called()  # no update was applied -> nothing to roll back
    m.supervise.assert_not_called()
    m.browser.assert_not_called()
    m.stop.assert_called_once_with(None)
    out = capsys.readouterr().out
    assert "启动失败：Streamlit 未通过健康检查" in out
    _assert_lock_released(m)


def test_main_turns_launcher_error_into_exit_code_one(monkeypatch, tmp_path, capsys):
    m = _setup_main(
        monkeypatch,
        tmp_path,
        launch_raises=launcher.LauncherError("端口 8765 已被占用。请关闭占用它的程序"),
    )

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 1
    m.supervise.assert_not_called()
    m.stop.assert_called_once_with(None)
    out = capsys.readouterr().out
    assert "启动失败：端口 8765 已被占用" in out
    _assert_lock_released(m)


def test_main_keyboard_interrupt_returns_zero_and_cleans_up(monkeypatch, tmp_path, capsys):
    m = _setup_main(monkeypatch, tmp_path, supervise_raises=KeyboardInterrupt())

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    m.stop.assert_called_once_with(m.proc)  # finally block stops the child
    out = capsys.readouterr().out
    assert "收到停止信号" in out
    _assert_lock_released(m)


def test_main_continues_when_installed_state_cannot_be_initialised(
    monkeypatch, tmp_path, capsys
):
    m = _setup_main(monkeypatch, tmp_path, ensure_raises=RuntimeError("disk is full"))

    rc = launcher.main(["--no-browser", "--port", "8765"])

    assert rc == 0
    m.ensure.assert_called_once_with(m.root)
    m.launch.assert_called_once_with(m.root, 8765)
    m.supervise.assert_called_once_with(m.root, m.proc, 8765, open_browser=False)
    out = capsys.readouterr().out
    assert "无法初始化安装状态" in out
    assert "disk is full" in out
    _assert_lock_released(m)


def test_main_check_only_prints_json_and_skips_launch(monkeypatch, tmp_path, capsys):
    payload = {"state": "up_to_date", "current_version": "0.3.0", "available": False}
    check = SimpleNamespace(to_dict=lambda: payload)
    m = _setup_main(monkeypatch, tmp_path)
    perform = Mock(return_value=check)
    monkeypatch.setattr(launcher.updater, "perform_check", perform)

    rc = launcher.main(["--check-only"])

    assert rc == 0
    perform.assert_called_once_with(m.root)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == payload
    m.prepare.assert_not_called()
    m.launch.assert_not_called()
    m.supervise.assert_not_called()
    m.stop.assert_not_called()
    assert not _lock_path(m).exists()  # check-only never takes the instance lock


def test_main_check_only_keeps_chinese_text_readable(monkeypatch, tmp_path, capsys):
    payload = {"state": "error", "error": "更新源不可用"}
    check = SimpleNamespace(to_dict=lambda: payload)
    _setup_main(monkeypatch, tmp_path)
    monkeypatch.setattr(launcher.updater, "perform_check", Mock(return_value=check))

    assert launcher.main(["--check-only"]) == 0
    out = capsys.readouterr().out
    assert "更新源不可用" in out  # ensure_ascii=False
    assert json.loads(out) == payload


def test_main_check_only_with_invalid_env_port_returns_two(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("RANKWATCH_PORT", "not-a-port")
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(["--check-only"])

    assert rc == 2
    perform = Mock()
    monkeypatch.setattr(launcher.updater, "perform_check", perform)
    perform.assert_not_called()
    out = capsys.readouterr().out
    assert "RANKWATCH_PORT 非法" in out
    assert not _lock_path(m).exists()
    _assert_lock_released(m)


def test_main_rejects_out_of_range_port_before_locking(monkeypatch, tmp_path, capsys):
    m = _setup_main(monkeypatch, tmp_path)

    rc = launcher.main(["--no-browser", "--no-update", "--port", "70000"])

    assert rc == 2
    m.ensure.assert_not_called()
    m.prepare.assert_not_called()
    m.launch.assert_not_called()
    m.stop.assert_not_called()
    out = capsys.readouterr().out
    assert "端口超出范围" in out
    assert not _lock_path(m).exists()
    _assert_lock_released(m)


def test_main_argparse_rejects_non_integer_port(monkeypatch, tmp_path, capsys):
    m = _setup_main(monkeypatch, tmp_path)

    with pytest.raises(SystemExit) as excinfo:
        launcher.main(["--port", "abc"])

    assert excinfo.value.code == 2
    assert not _lock_path(m).exists()
    m.ensure.assert_not_called()
    m.launch.assert_not_called()
    assert "argument --port" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "expect_browser"),
    [
        (["--port", "8765"], True),
        (["--port", "8765", "--no-browser"], False),
    ],
)
def test_main_when_already_running_opens_browser_and_exits_zero(
    monkeypatch, tmp_path, capsys, args, expect_browser
):
    m = _setup_main(monkeypatch, tmp_path)
    held = launcher.SingleInstanceLock(_lock_path(m))
    assert held.acquire() is True
    try:
        rc = launcher.main(args)
    finally:
        held.release()

    assert rc == 0
    m.ensure.assert_not_called()
    m.prepare.assert_not_called()
    m.preflight.assert_not_called()
    m.launch.assert_not_called()
    m.supervise.assert_not_called()
    m.stop.assert_not_called()
    if expect_browser:
        m.browser.assert_called_once_with("http://127.0.0.1:8765")
    else:
        m.browser.assert_not_called()
    out = capsys.readouterr().out
    assert "已在运行" in out
    assert "http://127.0.0.1:8765" in out
    _assert_lock_released(m)
