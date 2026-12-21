"""Worker 进程登记/存活/清理的测试，重点覆盖 Windows venv 启动器 PID 场景。

背景：Windows 上 `.venv\\Scripts\\python.exe` 是启动器；UI 的 Popen 拿到的是启动器
PID，而真正执行 `rankwatch.cli` 的子进程 PID 不同。若把启动器 PID 当“另一个 worker”，
worker 一启动就会报“已有刷新进程在运行”，随后被 UI 判为 interrupted。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from rankwatch import worker  # noqa: E402
from rankwatch.db import connect, init_db  # noqa: E402
from rankwatch.repository import Repository  # noqa: E402


class FakeRepo:
    def __init__(self, pid: int | None = None):
        self.state: dict[str, str] = {}
        if pid is not None:
            self.state[worker.WORKER_PID_KEY] = str(pid)

    def get_state(self, key: str, default: str = "") -> str:
        return self.state.get(key, default)

    def set_state(self, key: str, value: str) -> None:
        self.state[key] = value


@pytest.fixture
def fixed_pid(monkeypatch):
    monkeypatch.setattr(worker.os, "getpid", lambda: 4242)
    return 4242


def test_claim_accepts_launcher_pid_then_records_real_pid(fixed_pid, monkeypatch):
    repo = FakeRepo(pid=1111)  # UI 临时登记的 Windows venv 启动器 PID
    monkeypatch.setattr(worker, "pid_alive", lambda p: p == 1111)

    worker.claim_worker(repo, launcher_pid=1111)

    assert worker.get_worker_pid(repo) == fixed_pid
    assert worker.get_worker_pid(repo) != 1111


def test_claim_still_rejects_another_live_worker(fixed_pid, monkeypatch):
    repo = FakeRepo(pid=9999)
    monkeypatch.setattr(worker, "pid_alive", lambda p: p == 9999)

    with pytest.raises(RuntimeError, match="9999"):
        worker.claim_worker(repo, launcher_pid=1111)
    assert worker.get_worker_pid(repo) == 9999


def test_claim_replaces_dead_stale_pid(fixed_pid, monkeypatch):
    repo = FakeRepo(pid=9999)
    monkeypatch.setattr(worker, "pid_alive", lambda p: False)

    worker.claim_worker(repo, launcher_pid=1111)

    assert worker.get_worker_pid(repo) == fixed_pid


def test_release_clears_when_record_is_launcher(fixed_pid):
    repo = FakeRepo(pid=1111)

    worker.release_worker(repo, launcher_pid=1111)

    assert worker.get_worker_pid(repo) is None


def test_release_does_not_clear_other_worker(fixed_pid):
    repo = FakeRepo(pid=7777)

    worker.release_worker(repo, launcher_pid=1111)

    assert worker.get_worker_pid(repo) == 7777


def test_launcher_pid_from_env(monkeypatch):
    monkeypatch.setattr(worker.os, "getppid", lambda: 5555)
    monkeypatch.delenv(worker.WORKER_FROM_UI_ENV, raising=False)
    assert worker.launcher_pid_from_env() is None

    monkeypatch.setenv(worker.WORKER_FROM_UI_ENV, "1")
    assert worker.launcher_pid_from_env() == 5555


def test_real_subprocess_claim_and_release_with_launcher(tmp_path):
    """真实子进程 claim 时写入自己的真实 PID，退出即清理。

    兼容两种 Python：venv 启动器（Popen.pid 是启动器、实际子进程 PID 不同）
    与直接解释器（Popen.pid 就是子进程 PID，例如便携版运行时）。
    """
    db_path = tmp_path / "worker-test.db"
    init_db(db_path)
    conn = connect(db_path)
    repo = Repository(conn)
    repo.set_state(worker.WORKER_PID_KEY, "1")  # 一个几乎肯定已死亡的旧 PID

    probe = (
        "import os, sys\n"
        "from rankwatch.db import connect\n"
        "from rankwatch.repository import Repository\n"
        "from rankwatch.worker import claim_worker, release_worker, launcher_pid_from_env\n"
        "repo = Repository(connect(os.environ['RANKWATCH_TEST_DB']))\n"
        "launcher = launcher_pid_from_env()\n"
        "print('READY', os.getpid(), launcher, flush=True)\n"
        "sys.stdin.readline()\n"
        "claim_worker(repo, launcher_pid=launcher)\n"
        "print('CLAIMED', flush=True)\n"
        "sys.stdin.readline()\n"
        "release_worker(repo, launcher_pid=launcher)\n"
        "print('RELEASED', flush=True)\n"
    )
    env = os.environ.copy()
    env[worker.WORKER_FROM_UI_ENV] = "1"
    env["RANKWATCH_TEST_DB"] = str(db_path)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(_SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    project_root = str(Path(__file__).resolve().parents[1])

    proc = subprocess.Popen(
        [sys.executable, "-c", probe],
        cwd=project_root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        ready = proc.stdout.readline().strip().split()
        assert ready[0] == "READY", (ready, proc.stderr.read())
        actual_pid, launcher_pid = int(ready[1]), int(ready[2])
        if os.name == "nt":
            # venv 启动器：Popen.pid = 启动器 = 子进程的父进程；
            # 直接解释器：Popen.pid = 子进程 PID，launcher_pid 是调用方（pytest）PID。
            assert proc.pid in (actual_pid, launcher_pid)
        # 模拟 UI 在 Popen 后把 Popen.pid 临时登记到数据库
        repo.set_state(worker.WORKER_PID_KEY, str(proc.pid))
        proc.stdin.write("claim\n")
        proc.stdin.flush()
        claimed = proc.stdout.readline().strip()
        assert claimed == "CLAIMED", (claimed, proc.stderr.read())
        assert worker.get_worker_pid(repo) == actual_pid
        if actual_pid != proc.pid:
            assert worker.get_worker_pid(repo) != proc.pid
        proc.stdin.write("release\n")
        proc.stdin.flush()
        released = proc.stdout.readline().strip()
        assert released == "RELEASED", (released, proc.stderr.read())
        assert worker.get_worker_pid(repo) is None
        proc.wait(timeout=10)
        assert proc.returncode == 0, proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        conn.close()
