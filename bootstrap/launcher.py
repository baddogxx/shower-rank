#!/usr/bin/env python3
"""Stable Shower Rank launcher.

Responsibilities: single-instance lock, optional signed auto-update of the app
(or install of a staged update), application preflight, Streamlit startup with
health check, rollback on launch failure, and supervised "restart and update".

This file is deliberately small and conservative so it can be updated less
often than the application in ``src/``.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

try:  # executed as a module
    from . import updater
except ImportError:  # executed as ``python bootstrap/launcher.py``
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import updater  # type: ignore[no-redef]

STARTUP_TIMEOUT = 50.0
PREFLIGHT_TIMEOUT = 180.0
RESTART_POLL_SECONDS = 0.4


class LauncherError(RuntimeError):
    pass


def _log(root: Path, message: str) -> None:
    line = f"[{updater.now_iso()}] {message}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        path = root / ".update" / "launcher.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


class SingleInstanceLock:
    """A small OS-backed lock to stop two launchers updating/launching at once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None
        self._locked = False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a+b")
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(b"1")
            self._fh.flush()
        self._fh.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._locked = True
            return True
        except OSError:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
            self._locked = False
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except Exception:
            pass
        self._fh = None
        self._locked = False


def _read_port(argument: int | None = None) -> int:
    raw = argument if argument is not None else os.environ.get("RANKWATCH_PORT", "8501")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise LauncherError(f"RANKWATCH_PORT 非法：{raw!r}")
    if not 1 <= port <= 65535:
        raise LauncherError(f"端口超出范围：{port}")
    return port


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _child_env(root: Path, port: int) -> dict[str, str]:
    env = os.environ.copy()
    src = str(root / "src")
    old_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + old_path if old_path else "")
    env["RANKWATCH_LAUNCHED_BY"] = "launcher"
    env["RANKWATCH_PORT"] = str(port)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


def _port_in_use(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            return True
    except OSError:
        return False


def _health_ok(port: int, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(
            f"{base_url(port)}/_stcore/health", timeout=timeout
        ) as response:
            return response.status == 200 and response.read(16).strip() == b"ok"
    except Exception:
        return False


def wait_for_health(
    proc: subprocess.Popen[Any],
    port: int,
    *,
    timeout: float = STARTUP_TIMEOUT,
    interval: float = 0.4,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        if _health_ok(port):
            return True
        time.sleep(interval)
    return False


def _stop_process(proc: subprocess.Popen[Any] | None, timeout: float = 10.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def streamlit_command(root: Path, port: int) -> list[str]:
    return [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(root / "src" / "rankwatch" / "app.py"),
        "--server.address",
        "127.0.0.1",
        "--server.port",
        str(port),
        "--server.headless",
        "true",
        "--server.fileWatcherType",
        "none",
        "--browser.gatherUsageStats",
        "false",
    ]


def _spawn_streamlit(root: Path, port: int) -> subprocess.Popen[Any]:
    # After a supervised restart the old server may need a moment to release
    # the listening socket. Wait briefly before declaring the port occupied.
    deadline = time.monotonic() + 4.0
    while _port_in_use(port) and time.monotonic() < deadline:
        time.sleep(0.2)
    if _port_in_use(port):
        raise LauncherError(
            f"端口 {port} 已被占用。请关闭占用它的程序，或设置 RANKWATCH_PORT 换一个端口后重试。"
        )
    return subprocess.Popen(
        streamlit_command(root, port),
        cwd=str(root),
        env=_child_env(root, port),
    )


def launch_healthy(
    root: Path, port: int, *, timeout: float = STARTUP_TIMEOUT
) -> subprocess.Popen[Any] | None:
    proc = _spawn_streamlit(root, port)
    if wait_for_health(proc, port, timeout=timeout):
        return proc
    _stop_process(proc)
    return None


def run_preflight(root: Path, *, timeout: float = PREFLIGHT_TIMEOUT) -> tuple[bool, str]:
    """Import the new app, run migrations and apply taxonomy version changes."""

    env = _child_env(root, _read_port(None))
    env.pop("RANKWATCH_LAUNCHED_BY", None)
    cmd = [
        sys.executable,
        "-m",
        "rankwatch.cli",
        "reclassify",
        "--if-version-changed",
        "--json",
    ]
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"预检超时（{timeout:.0f}s）"
    except OSError as exc:
        return False, f"无法启动预检：{exc}"
    output = ((completed.stdout or "") + "\n" + (completed.stderr or "")).strip()
    return completed.returncode == 0, output[-3000:]


def _rollback_reason_summary(output: str) -> str:
    text = " ".join(output.split())
    return text[-400:] if text else "未知错误"


def prepare_startup_update(root: Path, *, allow_network: bool = True) -> dict[str, Any]:
    """Install a staged update, or auto-install an app-only update at startup.

    Runtime updates and bootstrap updates are intentionally not downloaded here;
    they are offered in the UI and installed through the same launcher protocol.
    """

    pending = updater.get_pending(root)
    if pending:
        target = str(pending.get("version") or "")
        try:
            current = updater.read_local_version(root)
            if not target or updater.compare_versions(target, current) <= 0:
                updater.discard_pending(root)
            else:
                applied = updater.apply_staged(root)
                _log(root, f"已安装待处理的更新：{current} → {applied.get('version')}")
                return {
                    "action": "applied",
                    "source": "pending",
                    "version": applied.get("version"),
                    "needs_runtime": applied.get("needs_runtime", False),
                }
        except updater.UpdateError as exc:
            _log(root, f"待处理更新安装失败，已放弃暂存：{exc}")
            try:
                updater.discard_pending(root)
            except Exception:
                pass
            return {"action": "failed", "source": "pending", "error": str(exc)}

    if not allow_network:
        return {"action": "none"}
    config = updater.load_update_config(root)
    if not config.get("auto_check", True) or not config.get("manifest_url"):
        return {"action": "none"}
    check = updater.perform_check(root)
    if check.state == "available" and check.available:
        if check.needs_runtime:
            _log(root, f"发现新版本 {check.latest_version}，需要下载运行时，请在应用内确认更新")
            return {
                "action": "manual_required",
                "reason": "runtime",
                "version": check.latest_version,
            }
        try:
            _log(root, f"发现应用更新 {check.latest_version}，正在自动下载并应用…")
            updater.stage_update(root, check=check)
            applied = updater.apply_staged(root)
            _log(root, f"应用更新已安装：{applied.get('version')}")
            return {
                "action": "applied",
                "source": "auto",
                "version": applied.get("version"),
                "needs_runtime": applied.get("needs_runtime", False),
            }
        except updater.UpdateError as exc:
            _log(root, f"自动更新失败，继续启动当前版本：{exc}")
            return {"action": "failed", "source": "auto", "error": str(exc)}
    if check.state == "requires_full_package":
        return {"action": "manual_required", "reason": "full", "version": check.latest_version}
    if check.state == "error":
        _log(root, f"启动时检查更新失败（不影响使用）：{check.error}")
        return {"action": "check_error", "error": check.error}
    return {"action": "none", "state": check.state}


def _preflight_after_apply(root: Path) -> tuple[bool, str]:
    ok, output = run_preflight(root)
    if ok:
        return True, output
    reason = f"新版本预检失败：{_rollback_reason_summary(output)}"
    _log(root, reason)
    try:
        updater.rollback(root, reason=reason)
    except Exception as exc:
        _log(root, f"预检失败后的回滚未完成：{exc}")
        return False, f"{reason}；回滚失败：{exc}"
    return False, reason


def _recover_after_launch_failure(root: Path, port: int) -> subprocess.Popen[Any] | None:
    reason = "新版本启动失败（健康检查未通过）"
    _log(root, reason + "，正在回滚并重启旧版本…")
    try:
        updater.rollback(root, reason=reason)
    except Exception as exc:
        _log(root, f"启动失败后的回滚未完成：{exc}")
        return None
    return launch_healthy(root, port)


def _supervise(
    root: Path,
    proc: subprocess.Popen[Any],
    port: int,
    *,
    open_browser: bool,
) -> int:
    while True:
        returncode = proc.poll()
        if returncode is not None:
            _log(root, f"应用进程已退出（退出码 {returncode}）。")
            return int(returncode) if returncode else 0
        request = updater.read_restart_request(root)
        if request is None:
            time.sleep(RESTART_POLL_SECONDS)
            continue
        if updater.worker_alive(root):
            # The UI should prevent this; if a request races with a refresh,
            # wait for the worker instead of interrupting its target files.
            time.sleep(1.0)
            continue
        pending = updater.get_pending(root)
        updater.clear_restart_request(root)
        if not pending:
            _log(root, "收到重启请求，但没有待安装的更新；忽略。")
            continue
        target = str(pending.get("version") or "")
        try:
            if updater.compare_versions(target, updater.read_local_version(root)) <= 0:
                updater.discard_pending(root)
                continue
        except updater.UpdateError:
            updater.discard_pending(root)
            continue

        _log(root, f"收到重启更新请求：准备安装 {target}…")
        _stop_process(proc)
        try:
            applied = updater.apply_staged(root)
        except updater.UpdateError as exc:
            _log(root, f"应用更新失败，继续运行当前版本：{exc}")
            new_proc = launch_healthy(root, port)
            if new_proc is None:
                return 1
            proc = new_proc
            continue
        _log(root, f"更新已应用：{applied.get('version')}，开始预检…")
        ok, _output = _preflight_after_apply(root)
        if not ok:
            _log(root, "预检未通过，已回滚；重新启动旧版本…")
            new_proc = launch_healthy(root, port)
            if new_proc is None:
                return 1
            proc = new_proc
            continue
        _log(root, "预检通过，启动新版本…")
        new_proc = launch_healthy(root, port)
        if new_proc is None:
            new_proc = _recover_after_launch_failure(root, port)
            if new_proc is None:
                return 1
        else:
            _log(root, f"更新完成，当前版本 {applied.get('version')}。")
        proc = new_proc
        if open_browser:
            webbrowser.open(base_url(port))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shower Rank launcher")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--no-update", action="store_true", help="跳过启动时自动更新")
    parser.add_argument("--check-only", action="store_true", help="只检查更新并输出 JSON 后退出")
    parser.add_argument("--port", type=int, help="覆盖 RANKWATCH_PORT")
    args = parser.parse_args(argv)
    root = updater.get_root()
    try:
        port = _read_port(args.port)
    except LauncherError as exc:
        _log(root, str(exc))
        return 2

    if args.check_only:
        check = updater.perform_check(root)
        print(json.dumps(check.to_dict(), ensure_ascii=False, indent=2))
        return 0

    lock = SingleInstanceLock(root / ".update" / "launcher.lock")
    if not lock.acquire():
        if not args.no_browser:
            webbrowser.open(base_url(port))
        _log(root, f"Shower Rank 已在运行：{base_url(port)}")
        return 0
    proc: subprocess.Popen[Any] | None = None
    try:
        try:
            updater.ensure_installed_state(root)
        except Exception as exc:
            _log(root, f"无法初始化安装状态（继续启动）：{exc}")
        _log(root, f"[Shower Rank] Serving at {base_url(port)}")
        _log(root, f"[Shower Rank] 使用 {sys.executable}")
        _log(root, "[Shower Rank] 关闭本窗口或按 Ctrl+C 可停止服务。")
        if not args.no_browser:
            _log(root, "[Shower Rank] 启动完成后会自动打开浏览器；若未打开，请手动访问上面的地址。")

        event: dict[str, Any] = {"action": "none"}
        if not args.no_update:
            event = prepare_startup_update(root)
            if event.get("action") == "applied":
                ok, _output = _preflight_after_apply(root)
                if not ok:
                    event = {"action": "rolled_back", "error": "预检未通过，已回滚"}
                else:
                    event["preflight"] = True

        proc = launch_healthy(root, port)
        if proc is None and event.get("action") == "applied":
            proc = _recover_after_launch_failure(root, port)
            event = {"action": "rolled_back", "error": "启动健康检查失败，已回滚"}
        if proc is None:
            _log(root, "启动失败：Streamlit 未通过健康检查或因端口/依赖错误退出。")
            return 1
        if not args.no_browser:
            try:
                webbrowser.open(base_url(port))
            except Exception:
                pass
        _log(root, f"[Shower Rank] 就绪：{base_url(port)}；按 Ctrl+C 停止。")
        return _supervise(root, proc, port, open_browser=not args.no_browser)
    except KeyboardInterrupt:
        _log(root, "收到停止信号，正在关闭…")
        return 0
    except LauncherError as exc:
        _log(root, f"启动失败：{exc}")
        return 1
    finally:
        _stop_process(proc)
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
