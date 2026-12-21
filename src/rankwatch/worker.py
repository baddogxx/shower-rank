"""刷新 Worker 子进程的 PID 记录、存活探测与启动。

不引入调度器：只有用户点击（或 CLI 显式执行）才会启动刷新进程。UI 用这里的
`reconcile_stale_runs` 区分“worker 还在跑”与“上次进程已崩溃/被杀”：
* PID 仍存活 → 不改数据库，UI 继续轮询；
* PID 已不存在（或无记录）→ 把遗留 running 轮次标为 interrupted，可继续本轮。

Windows 的 venv `python.exe` 是一个启动器：`Popen` 返回的是启动器的 PID，真正执行
`rankwatch.cli` 的解释器是它的子进程，PID 与启动器不同。因此：
* 父进程（UI）先把启动器 PID 临时记为 worker_pid，用于启动阶段的存活判断；
* 子进程通过环境变量 `RANKWATCH_WORKER_FROM_UI` 知道自己由 UI 启动，于是把
  `os.getppid()`（即启动器 PID）也视为“自己人”；`claim_worker` 通过后立即把
  worker_pid 改写为自己的真实 PID；
* 结束后 `release_worker` 同时认自己的 PID 与启动器 PID，确保清理。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import AppPaths
from .repository import Repository
from .timeutil import utc_now_iso


WORKER_PID_KEY = "worker_pid"
WORKER_STARTED_KEY = "worker_started_at"
WORKER_FROM_UI_ENV = "RANKWATCH_WORKER_FROM_UI"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return int(code.value) == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_worker_pid(repo: Repository) -> int | None:
    raw = repo.get_state(WORKER_PID_KEY, "") or ""
    try:
        return int(raw)
    except ValueError:
        return None


def set_worker_pid(repo: Repository, pid: int) -> None:
    repo.set_state(WORKER_PID_KEY, str(int(pid)))
    repo.set_state(WORKER_STARTED_KEY, utc_now_iso())


def clear_worker_pid(repo: Repository) -> None:
    repo.set_state(WORKER_PID_KEY, "")
    repo.set_state(WORKER_STARTED_KEY, "")


def launcher_pid_from_env() -> int | None:
    """UI 启动的 worker 返回其父进程（Windows venv 启动器）PID；手动 CLI 返回 None。

    Windows 上 venv 的 `python.exe` 会再启动真正的解释器子进程；`Popen.pid` 是
    启动器，而子进程里的真实 `os.getpid()` 不同。`spawn_refresh_worker` 只用
    `Popen.pid` 临时登记，子进程据此把启动器视为本次 worker 的一部分。
    """
    if os.environ.get(WORKER_FROM_UI_ENV) != "1":
        return None
    ppid = os.getppid()
    return ppid if ppid > 0 else None


def is_worker_alive(repo: Repository) -> bool:
    pid = get_worker_pid(repo)
    return bool(pid and pid_alive(pid))


def reconcile_stale_runs(repo: Repository) -> int:
    """worker 已死亡时，把残留 running 轮次标记为 interrupted；返回影响行数。"""
    running = repo.get_latest_running_run()
    if running is None:
        return 0
    if is_worker_alive(repo):
        return 0
    return repo.interrupt_stale_runs()


def claim_worker(
    repo: Repository,
    *,
    allow_same_pid: bool = True,
    launcher_pid: int | None = None,
) -> None:
    """当前进程成为唯一刷新 worker；若发现另一个存活 worker 则抛 RuntimeError。

    `launcher_pid` 是 Windows venv 启动器的 PID（由 UI 的 `spawn_refresh_worker`
    通过环境变量让子进程用 `os.getppid()` 得到）。它属于本次 worker 的“自己人”，
    不能当成另一个 worker；通过校验后把记录改写为当前真实 PID，后续存活检测才准确。
    """
    pid = os.getpid()
    current = get_worker_pid(repo)
    own_pids = {pid}
    if launcher_pid is not None and launcher_pid > 0:
        own_pids.add(int(launcher_pid))
    if current and current not in own_pids and pid_alive(current):
        raise RuntimeError(f"已有刷新进程在运行（PID {current}），请等待它结束")
    if not (allow_same_pid and current == pid):
        set_worker_pid(repo, pid)


def release_worker(repo: Repository, *, launcher_pid: int | None = None) -> None:
    """仅当记录的是本次 worker（真实 PID 或其启动器 PID）时才清除。

    这样既不会在正常退出后留下无效 PID，也不会误清另一个更新启动的 worker。
    """
    own_pids = {os.getpid()}
    if launcher_pid is not None and launcher_pid > 0:
        own_pids.add(int(launcher_pid))
    if get_worker_pid(repo) in own_pids:
        clear_worker_pid(repo)


def log_path_for(paths: AppPaths, run_id: int) -> Path:
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    return paths.logs_dir / f"refresh-run-{run_id}.log"


def spawn_refresh_worker(paths: AppPaths, repo: Repository, run_id: int) -> int:
    """用当前 Python 启动独立刷新进程并登记 PID；返回子进程 PID。

    子进程重新导入 rankwatch；不依赖 Streamlit 线程或会话状态。日志写入
    `data/logs/refresh-run-<run_id>.log`；父进程立即关闭自己持有的日志句柄。
    """
    if is_worker_alive(repo):
        existing = get_worker_pid(repo)
        raise RuntimeError(f"已有刷新进程在运行（PID {existing}）")

    previous_pid = get_worker_pid(repo)
    log_path = log_path_for(paths, run_id)
    cmd = [sys.executable, "-m", "rankwatch.cli", "refresh", "--run-id", str(run_id)]
    env = os.environ.copy()
    src_dir = str(Path(paths.root) / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_dir + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env[WORKER_FROM_UI_ENV] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    log_file = open(log_path, "ab")
    try:
        log_file.write(
            f"\n===== {utc_now_iso()} start worker for run {run_id} =====\n".encode("utf-8")
        )
        log_file.flush()
        proc = subprocess.Popen(
            cmd,
            cwd=str(paths.root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        # 子进程可能已经先 claim 并把 worker_pid 改写成真实 PID；只有它尚未改写时，
        # 才把启动器 PID 临时写入作为启动阶段的存活凭证（Windows venv 启动器场景）。
        after_pid = get_worker_pid(repo)
        if after_pid is None or after_pid == previous_pid:
            set_worker_pid(repo, proc.pid)
        return int(proc.pid)
    finally:
        log_file.close()


__all__ = [
    "WORKER_PID_KEY",
    "WORKER_STARTED_KEY",
    "WORKER_FROM_UI_ENV",
    "pid_alive",
    "get_worker_pid",
    "set_worker_pid",
    "clear_worker_pid",
    "launcher_pid_from_env",
    "is_worker_alive",
    "reconcile_stale_runs",
    "claim_worker",
    "release_worker",
    "log_path_for",
    "spawn_refresh_worker",
]
