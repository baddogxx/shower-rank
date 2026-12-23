"""v0.3.0「软件更新」面板：检查更新、后台下载暂存、重启安装与结果提示。

本模块只负责「数据与设置」页的软件更新区域，本身不改变更新器的状态机：

* 状态来源：只读 ``<root>/.update/state.json`` 与 ``<root>/.update/pending.json``
  （由 ``bootstrap/updater.py`` / ``bootstrap/updater_cli.py`` 维护）；UI 不写这两个文件，
  也不写 ``config/update.json``。
* 检查更新：同步调用 ``sys.executable bootstrap/updater_cli.py check --json``（带超时），
  更新器自己把结果写回 ``state.json``；UI 只解析 stdout 用于提示失败原因。
* 下载/暂存：用 ``subprocess.Popen([... "stage", "--json"])`` 在后台启动，不阻塞页面；
  下载期间由 ``@st.fragment(run_every="1s")`` 只轮询下载进度区域，不 sleep、不整页 rerun。
* 重启安装：只有「由启动器启动（``RANKWATCH_LAUNCHED_BY=launcher``）且没有存活的刷新
  worker」时才允许点击；点击后只写 ``.update/restart.request``，由启动器监听并执行
  安装/重启。写入的 ``version`` 始终取 ``pending.json`` 的版本，而不是最新版本号。
* 下载完成后是否可安装以 ``pending.json`` + ``download.status == "done"`` 为准，
  不会因为检查更新（保留旧 pending）而丢失已暂存的更新。
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import streamlit as st

from . import __version__ as _PACKAGE_VERSION
from . import worker

# 下载期间进度区域的轮询间隔（仅 fragment 重新执行，不整页刷新）。
POLL_INTERVAL = "1s"
# 「检查更新」同步子进程的超时（CI 更新源 5s + manifest 5s + 余量）。
CHECK_TIMEOUT_SECONDS = 35.0
# 点击「下载更新」后等待后台进程首次写 state 的宽限时间；超时后允许重新开始。
LAUNCH_GUARD_SECONDS = 20.0
# 下载中 state 超过这么久没有更新，就提示可能已停滞并允许重新开始下载。
STALE_DOWNLOAD_SECONDS = 180.0
LAUNCHED_BY_ENV = "RANKWATCH_LAUNCHED_BY"
LAUNCHER_MARKER = "launcher"
DEFAULT_CHANNEL = "stable"
UNKNOWN_VERSION = "0.0.0"

STATE_REL = Path(".update") / "state.json"
PENDING_REL = Path(".update") / "pending.json"
RESTART_REL = Path(".update") / "restart.request"
UPDATE_CONFIG_REL = Path("config") / "update.json"
_CLI_REL = Path("bootstrap") / "updater_cli.py"

_FLASH_KEY = "rankwatch_update_flash"
_LAUNCH_KEY = "rankwatch_update_launch"
_DOWNLOAD_STATUSES = frozenset({"idle", "downloading", "done", "error"})
_KNOWN_STATE_KEYS = frozenset(
    {
        "schema",
        "state",
        "last_checked_at",
        "last_check_ok",
        "last_error",
        "current_version",
        "latest_version",
        "latest_notes",
        "update_available",
        "available",
        "app_size",
        "runtime_size",
        "needs_runtime",
        "requires_full_package",
        "download",
        "last_apply",
    }
)
_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")


# --------------------------------------------------------------------------- paths / 基础读取


def update_root() -> Path:
    """Return the install root used by the UI; ``RANKWATCH_HOME`` wins (same as updater)."""

    override = os.environ.get("RANKWATCH_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _cli_path(root: Path | str | None = None) -> Path:
    base_dir = Path(root) if root is not None else update_root()
    return base_dir / _CLI_REL


def _data_dir(root: Path) -> Path:
    override = os.environ.get("RANKWATCH_DATA_DIR", "").strip()
    if override:
        path = Path(override).expanduser()
        return path if path.is_absolute() else (root / path).resolve()
    return root / "data"


def _python_executable() -> str:
    return sys.executable or "python"


def _read_json_file(path: Path) -> Any:
    """Read JSON, returning ``None`` for missing/corrupt files (UI must not crash)."""

    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return None


def _read_text_quiet(path: Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return ""


def _unlink_quiet(path: Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _coerce_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _coerce_version(value: Any) -> str | None:
    text = _coerce_text(value)
    return text or None


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off", ""}:
            return False
    return default


def _to_optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return None


def _coerce_size(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return int(number)


def _coerce_percent(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    number = float(value)
    if not math.isfinite(number):
        return 0
    return max(0, min(100, int(number)))


def _resolve_current_version(current_version: Any = None) -> str:
    return _coerce_text(current_version) or _coerce_text(_PACKAGE_VERSION) or UNKNOWN_VERSION


# --------------------------------------------------------------------------- state / pending / config


def default_state(current_version: str | None = None) -> dict[str, Any]:
    """契约里的 state.json 默认值（缺失字段、损坏文件都退回这里）。"""

    return {
        "last_checked_at": None,
        "last_check_ok": None,
        "last_error": None,
        "current_version": _resolve_current_version(current_version),
        "latest_version": None,
        "latest_notes": "",
        "update_available": False,
        "app_size": None,
        "runtime_size": None,
        "needs_runtime": False,
        "requires_full_package": False,
        "download": {"status": "idle", "percent": 0, "message": "", "error": None},
        "last_apply": {
            "ok": None,
            "rolled_back": False,
            "version": None,
            "error": None,
            "at": None,
        },
    }


def load_state(
    root: Path | str | None = None, *, current_version: str | None = None
) -> dict[str, Any]:
    """只读加载 ``.update/state.json`` 并补齐默认值；任何异常字段都安全降级。"""

    base_dir = Path(root) if root is not None else update_root()
    state = default_state(current_version)
    raw = _read_json_file(base_dir / STATE_REL)
    if not isinstance(raw, dict):
        return state

    state["last_checked_at"] = _coerce_text(raw.get("last_checked_at")) or None
    state["last_check_ok"] = _to_optional_bool(raw.get("last_check_ok"))
    state["last_error"] = _coerce_text(raw.get("last_error")) or None
    state["current_version"] = _coerce_version(raw.get("current_version")) or state["current_version"]
    state["latest_version"] = _coerce_version(raw.get("latest_version"))
    state["latest_notes"] = _coerce_text(raw.get("latest_notes"))
    if "update_available" in raw:
        state["update_available"] = _to_bool(raw.get("update_available"), False)
    else:  # 兼容 check --json payload 的 available 字段
        state["update_available"] = _to_bool(raw.get("available"), False)
    state["app_size"] = _coerce_size(raw.get("app_size"))
    state["runtime_size"] = _coerce_size(raw.get("runtime_size"))
    state["needs_runtime"] = _to_bool(raw.get("needs_runtime"), False)
    state["requires_full_package"] = _to_bool(raw.get("requires_full_package"), False)

    download = raw.get("download")
    if isinstance(download, Mapping):
        status = _coerce_text(download.get("status")).lower()
        state["download"] = {
            "status": status if status in _DOWNLOAD_STATUSES else "idle",
            "percent": _coerce_percent(download.get("percent")),
            "message": _coerce_text(download.get("message")),
            "error": _coerce_text(download.get("error")) or None,
        }

    last_apply = raw.get("last_apply")
    if isinstance(last_apply, Mapping):
        normalized_apply: dict[str, Any] = {
            "ok": _to_optional_bool(last_apply.get("ok")),
            "rolled_back": _to_bool(last_apply.get("rolled_back"), False),
            "version": _coerce_version(last_apply.get("version")),
            "error": _coerce_text(last_apply.get("error")) or None,
            "at": _coerce_text(last_apply.get("at")) or None,
        }
        if "to_version" in last_apply:  # 回滚时 updater 额外记录回滚到的版本
            normalized_apply["to_version"] = _coerce_version(last_apply.get("to_version"))
        state["last_apply"] = normalized_apply

    # state / schema / channel / manifest_url 等扩展字段原样保留，供状态判断与排障使用。
    for key, value in raw.items():
        if key not in _KNOWN_STATE_KEYS:
            state[key] = value
    return state


def load_pending(root: Path | str | None = None) -> dict[str, Any] | None:
    """只读加载 ``.update/pending.json``；没有合法版本号时视为没有待安装更新。"""

    base_dir = Path(root) if root is not None else update_root()
    raw = _read_json_file(base_dir / PENDING_REL)
    if not isinstance(raw, dict):
        return None
    version = _coerce_version(raw.get("version"))
    if not version:
        return None
    pending = dict(raw)
    pending["version"] = version
    pending["needs_runtime"] = _to_bool(raw.get("needs_runtime"), False)
    pending["staged_at"] = _coerce_text(raw.get("staged_at")) or None
    return pending


def load_restart_request(root: Path | str | None = None) -> dict[str, Any] | None:
    """只读加载 ``.update/restart.request``；文件不存在或损坏返回 ``None``。"""

    base_dir = Path(root) if root is not None else update_root()
    raw = _read_json_file(base_dir / RESTART_REL)
    if not isinstance(raw, dict):
        return None
    version = _coerce_version(raw.get("version"))
    requested_at = _coerce_text(raw.get("requested_at")) or None
    if not version and not requested_at:
        return None
    return {"requested_at": requested_at, "version": version or ""}


def load_update_config(root: Path | str | None = None) -> dict[str, Any]:
    """按更新器的规则解析更新源配置（仓库 config → 数据目录 config → 环境变量覆盖）。"""

    base_dir = Path(root) if root is not None else update_root()
    base: dict[str, Any] = {"manifest_url": "", "channel": DEFAULT_CHANNEL, "auto_check": True}

    def _overlay(path: Path) -> None:
        data = _read_json_file(path)
        if isinstance(data, dict):
            for key in ("manifest_url", "channel", "auto_check"):
                if key in data:
                    base[key] = data[key]

    _overlay(base_dir / UPDATE_CONFIG_REL)
    user_file = _data_dir(base_dir) / "config" / "update.json"
    if user_file.is_file():
        _overlay(user_file)

    env_url = os.environ.get("RANKWATCH_UPDATE_URL", "").strip()
    if env_url:
        base["manifest_url"] = env_url

    url = base["manifest_url"].strip() if isinstance(base["manifest_url"], str) else ""
    channel = base["channel"] if isinstance(base["channel"], str) else ""
    channel = channel.strip() or DEFAULT_CHANNEL
    auto_check = base["auto_check"] if isinstance(base["auto_check"], bool) else True
    return {
        "manifest_url": url,
        "channel": channel,
        "auto_check": auto_check,
        "configured": bool(url),
    }


def update_configured(root: Path | str | None = None) -> bool:
    return bool(load_update_config(root)["configured"])


# --------------------------------------------------------------------------- 纯展示 / 判定 helper


def format_version(version: Any) -> str:
    """把 ``0.3.1`` 显示成 ``v0.3.1``；空值返回空串。"""

    text = _coerce_text(version)
    if not text:
        return ""
    if text[:1] in {"v", "V"} and len(text) > 1:
        return "v" + text[1:]
    return f"v{text}"


def format_size(size: Any) -> str:
    """把字节数格式化成人类可读大小；未知/非法值显示 ``—``。"""

    if size is None or isinstance(size, bool):
        return "—"
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(value) or value < 0:
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024.0
        index += 1
    if index == 0:
        return f"{int(round(value))} B"
    if value >= 100:
        return f"{value:.0f} {units[index]}"
    if value >= 10:
        return f"{value:.1f} {units[index]}"
    return f"{value:.2f} {units[index]}"


def format_time(value: Any) -> str:
    """把 UTC ISO 时间显示成本地时间；无法解析时原样返回。"""

    text = _coerce_text(value)
    if not text:
        return ""
    raw = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return text
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _semver_tuple(value: Any) -> tuple[int, int, int] | None:
    text = _coerce_text(value)
    match = _SEMVER_RE.match(text)
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def compare_semver(left: Any, right: Any) -> int | None:
    """比较两个版本号：左大返回 1、相等 0、左小 -1；任一无法解析返回 ``None``。"""

    a = _semver_tuple(left)
    b = _semver_tuple(right)
    if a is None or b is None:
        return None
    return (a > b) - (a < b)


def is_launcher_managed(environ: Mapping[str, str] | None = None) -> bool:
    """是否由启动器（launcher）拉起；只有启动器能监听重启请求并完成安装。"""

    source = os.environ if environ is None else environ
    return source.get(LAUNCHED_BY_ENV) == LAUNCHER_MARKER


def _worker_alive(repo: Any) -> bool:
    """刷新 worker 是否存活；拿不到 repo 时保守视为存活（宁可不重启）。"""

    if repo is None:
        return True
    try:
        return bool(worker.is_worker_alive(repo))
    except Exception:
        return True


def restart_block_reason(
    *,
    repo: Any = None,
    environ: Mapping[str, str] | None = None,
    worker_alive: bool | None = None,
) -> str | None:
    """返回不能重启的原因；``None`` 表示现在可以安全写入重启请求。

    * ``not_launcher``：不是启动器拉起的进程，写 restart.request 也不会有人处理；
    * ``worker_alive``：刷新 worker 仍在运行，重启会打断刷新；
    * ``worker_unknown``：没有 repo 也没有显式传入 worker 状态，无法确认是否安全。
    """

    if not is_launcher_managed(environ):
        return "not_launcher"
    if worker_alive is None:
        if repo is None:
            return "worker_unknown"
        worker_alive = _worker_alive(repo)
    if worker_alive:
        return "worker_alive"
    return None


def describe_last_apply(last_apply: Any) -> dict[str, Any] | None:
    """把 ``last_apply`` 归一成展示信息：成功 / 已回滚 / 失败；没有结果返回 ``None``。"""

    if not isinstance(last_apply, Mapping):
        return None
    ok = _to_optional_bool(last_apply.get("ok"))
    rolled_back = _to_bool(last_apply.get("rolled_back"), False)
    version = format_version(last_apply.get("version"))
    to_version = format_version(last_apply.get("to_version"))
    error = _coerce_text(last_apply.get("error"))
    at = format_time(last_apply.get("at"))

    if rolled_back:
        target = to_version or "原版本"
        prefix = f"上次更新（{version}）" if version else "上次更新"
        message = f"{prefix}安装未完成，已自动回滚到 {target}。"
        if error:
            message += f"原因：{error}"
        return {
            "kind": "rolled_back",
            "title": "更新已回滚",
            "message": message,
            "at": at,
        }
    if ok is True:
        message = f"更新 {version} 已成功安装。" if version else "更新已成功安装。"
        if at:
            message += f"（{at}）"
        return {"kind": "success", "title": "更新安装成功", "message": message, "at": at}
    if ok is False:
        prefix = f"上次更新（{version}）" if version else "上次更新"
        message = f"{prefix}安装失败。"
        if error:
            message += f"原因：{error}"
        return {"kind": "error", "title": "更新安装失败", "message": message, "at": at}
    return None


def derive_update_status(
    state: Mapping[str, Any] | None,
    pending: Mapping[str, Any] | None = None,
    *,
    configured: bool = True,
    launching: bool = False,
) -> dict[str, Any]:
    """根据 state / pending 决定面板展示哪一种状态。

    优先级（与更新器契约一致）：刚启动下载 → 下载中 → 已暂存（pending + done）
    → 未配置更新源 → 失败 → 需要完整安装包 → 有可用更新 → 已是最新 → 未知。

    ``pending.version`` 存在且 ``download.status == "done"`` 时就是「已暂存」，
    不管更新源之后是否又发布了更新的版本，也不管当前配置是否还在。
    """

    state = state if isinstance(state, Mapping) else {}
    download = state.get("download") if isinstance(state.get("download"), Mapping) else {}
    dl_status = _coerce_text(download.get("status")).lower() or "idle"
    dl_message = _coerce_text(download.get("message"))
    dl_error = _coerce_text(download.get("error"))
    pending = pending if isinstance(pending, Mapping) else None
    pending_version = _coerce_version(pending.get("version")) if pending else None
    latest_version = _coerce_version(state.get("latest_version"))
    current_version = _coerce_version(state.get("current_version"))
    state_name = _coerce_text(state.get("state")).lower()
    last_error = _coerce_text(state.get("last_error"))
    last_check_ok = state.get("last_check_ok")

    if launching:
        return {
            "code": "downloading",
            "starting": True,
            "percent": 0,
            "message": "正在启动下载进程…",
            "version": latest_version,
            "pending_version": pending_version,
        }
    if dl_status == "downloading":
        return {
            "code": "downloading",
            "starting": False,
            "percent": _coerce_percent(download.get("percent")),
            "message": dl_message or "正在下载更新…",
            "version": latest_version or pending_version,
            "pending_version": pending_version,
        }
    if pending_version and dl_status == "done":
        return {
            "code": "staged_ready",
            "version": pending_version,
            "latest_version": latest_version,
            "message": f"更新 {format_version(pending_version)} 已下载完成，重启后安装。",
        }
    if not configured or state_name == "not_configured":
        return {
            "code": "unconfigured",
            "message": "尚未配置更新源。",
        }
    if dl_status == "error":
        return {
            "code": "error",
            "scope": "download",
            "title": "下载更新失败",
            "message": dl_error or "下载或校验更新失败，请重新下载。",
            "detail": dl_message or None,
            "version": latest_version or pending_version,
        }
    check_failed = last_check_ok is False and bool(last_error or _coerce_text(state.get("last_checked_at")))
    if state_name == "error" or check_failed:
        return {
            "code": "error",
            "scope": "check",
            "title": "检查更新失败",
            "message": last_error or "检查更新失败，请稍后重试。",
            "version": latest_version,
        }
    if _to_bool(state.get("requires_full_package"), False) or state_name == "requires_full_package":
        return {
            "code": "requires_full_package",
            "version": latest_version,
            "message": "此次更新需要下载完整安装包。",
        }
    if _to_bool(state.get("update_available"), False):
        return {
            "code": "available",
            "version": latest_version,
            "latest_version": latest_version,
            "message": f"发现新版本 {format_version(latest_version)}。"
            if latest_version
            else "发现新版本。",
        }
    if last_check_ok is True or state_name == "up_to_date":
        return {
            "code": "up_to_date",
            "version": latest_version or current_version,
            "message": "当前已是最新版本。",
        }
    return {"code": "unknown", "message": "尚未检查更新。"}


def _check_summary(state: Mapping[str, Any], *, configured: bool) -> str:
    if not configured:
        return "尚未配置更新源，暂时无法在线检查更新。"
    parts: list[str] = []
    checked_at = format_time(state.get("last_checked_at"))
    if checked_at:
        parts.append(f"上次检查：{checked_at}")
    last_error = _coerce_text(state.get("last_error"))
    if state.get("last_check_ok") is False and (last_error or checked_at):
        parts.append("检查失败")
    elif state.get("update_available") is True and state.get("latest_version"):
        parts.append(f"发现新版本 {format_version(state.get('latest_version'))}")
    elif state.get("last_check_ok") is True:
        parts.append("已是最新版本")
    if not parts:
        return "尚未检查更新。"
    return " · ".join(parts)


# --------------------------------------------------------------------------- 写重启请求 / 子进程


def request_restart(
    root: Path | str | None = None,
    version: str | None = None,
    *,
    requested_at: str | None = None,
) -> Path:
    """写入 ``.update/restart.request``（只写这一个文件），返回其路径。

    ``version`` 缺省时使用 ``pending.json`` 的版本；没有待安装更新时抛 ``ValueError``。
    """

    base_dir = Path(root) if root is not None else update_root()
    target = _coerce_version(version)
    if not target:
        pending = load_pending(base_dir)
        target = _coerce_version(pending.get("version")) if pending else None
    if not target:
        raise ValueError("缺少待安装的更新版本号，无法写入重启请求。")
    stamp = _coerce_text(requested_at) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {"requested_at": stamp, "version": target}
    path = base_dir / RESTART_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return path


def _subprocess_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["RANKWATCH_HOME"] = str(Path(root))
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _missing_cli_message(action: str) -> str:
    return (
        f"未找到更新器脚本 {_CLI_REL.as_posix()}，无法{action}。"
        "请确认应用安装完整（可重新解压完整安装包）后再试。"
    )


def _extract_json(text: Any) -> dict[str, Any] | None:
    """从（可能混有日志行的）文本里解析出 JSON 对象；解析失败返回 ``None``。"""

    raw = text.strip() if isinstance(text, str) else ""
    if not raw:
        return None
    candidates: list[str] = [raw]
    lines = raw.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if line.startswith("{"):
            candidates.append("\n".join(lines[index:]).strip())
            candidates.append(line)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    # stdout 里 JSON 前后混有日志行：从头扫描每个 "{"，解码成功后跳过对象内部，
    # 这样多行 pretty JSON 后面再跟日志也能正确取出第一个完整的 JSON 对象。
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = raw.find("{", pos)
        if start == -1:
            return None
        try:
            data, end = decoder.raw_decode(raw, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(data, dict):
            return data
        pos = end


def _process_error_message(proc: Any) -> str:
    code = getattr(proc, "returncode", None)
    detail = ""
    for stream_name in ("stderr", "stdout"):
        raw = getattr(proc, stream_name, "") or ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        lines = [line.strip() for line in str(raw).splitlines() if line.strip()]
        if lines:
            detail = lines[-1][:240]
            break
    base = f"更新器执行失败（退出码 {code}）"
    return f"{base}：{detail}" if detail else base


def run_check(
    root: Path | str | None = None, *, timeout: float = CHECK_TIMEOUT_SECONDS
) -> tuple[bool, str]:
    """同步运行 ``updater_cli.py check --json``；返回 ``(是否成功, 失败原因)``。

    更新器自己把结果写进 ``state.json``；这里只解析 stdout 里的 JSON 来区分成败，
    ``check`` 进程恒 exit 0，错误放在 ``state == "error"`` 与 ``error`` 字段里。
    """

    base_dir = Path(root) if root is not None else update_root()
    cli = _cli_path(base_dir)
    if not cli.is_file():
        return False, _missing_cli_message("检查更新")
    cmd = [_python_executable(), str(cli), "check", "--json"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout)),
            env=_subprocess_env(base_dir),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"检查更新超时（超过 {int(timeout)} 秒仍未完成），请检查网络或更新源后重试。"
    except FileNotFoundError:
        return False, "未找到可用的 Python 解释器，无法运行更新器。"
    except OSError as exc:
        return False, f"无法启动更新器：{exc}"

    payload = _extract_json(getattr(proc, "stdout", ""))
    if isinstance(payload, dict):
        status = _coerce_text(payload.get("state")).lower()
        error = _coerce_text(payload.get("error"))
        if status == "error" or error:
            return False, error or "检查更新失败，请稍后重试。"
        if payload.get("ok") is False:
            return False, error or "检查更新失败，请稍后重试。"
        if proc.returncode != 0:
            return False, _process_error_message(proc)
        return True, ""

    if proc.returncode != 0:
        return False, _process_error_message(proc)
    # stdout 没有 JSON（例如被日志污染）：退回看 state 是否已被更新器刷新。
    state = load_state(base_dir)
    last_error = _coerce_text(state.get("last_error"))
    if last_error and state.get("last_check_ok") is not True:
        return False, last_error
    if state.get("last_checked_at"):
        return True, ""
    return False, "更新器没有返回可识别的检查结果，请稍后重试。"


def _error_reflected(state: Mapping[str, Any], message: Any) -> bool:
    """失败信息是否已经写进 state（避免 flash 提示与状态卡重复报错）。"""

    text = _coerce_text(message)
    if not text:
        return False
    download = state.get("download") if isinstance(state.get("download"), Mapping) else {}
    for candidate in (state.get("last_error"), download.get("error")):
        value = _coerce_text(candidate)
        if value and (text == value or text in value or value in text):
            return True
    return False


def _new_stage_log_path() -> Path:
    try:
        fd, name = tempfile.mkstemp(prefix="rankwatch-stage-", suffix=".log")
        os.close(fd)
        return Path(name)
    except OSError:
        return Path(tempfile.gettempdir()) / f"rankwatch-stage-{os.getpid()}-{int(time.time() * 1000)}.log"


def _spawn_error_message(exc: BaseException) -> str:
    detail = str(exc).strip()
    if isinstance(exc, FileNotFoundError):
        return "未找到可用的 Python 解释器或更新器，无法启动下载。请确认应用安装完整后再试。"
    if isinstance(exc, PermissionError):
        return "无法启动下载进程（权限不足）。请关闭占用程序后重试，或手动下载完整安装包。"
    if detail:
        return f"无法启动下载进程：{detail[:200]}"
    return "无法启动下载进程，请稍后重试。"


def _spawn_stage(root: Path) -> bool:
    """后台启动 ``updater_cli.py stage --json``（不等待）；成功返回 ``True``。

    子进程的 stdout/stderr 写入临时日志，状态仍由更新器写 ``state.json``；
    session_state 记录启动时刻与 state 的 mtime 快照，用来判断「进程已退出但没写状态」。
    """

    base_dir = Path(root)
    cli = _cli_path(base_dir)
    if not cli.is_file():
        _set_flash("error", "下载更新失败", _missing_cli_message("下载更新"))
        return False
    log_path = _new_stage_log_path()
    launch: dict[str, Any] = {
        "at": time.time(),
        "mtime": _state_mtime_ns(base_dir),
        "log": str(log_path),
        "proc": None,
    }
    _session_set(_LAUNCH_KEY, launch)
    cmd = [_python_executable(), str(cli), "stage", "--json"]
    kwargs: dict[str, Any] = {}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    if creationflags:
        kwargs["creationflags"] = creationflags
    try:
        with open(log_path, "wb") as log_fh:
            proc = subprocess.Popen(
                cmd,
                cwd=str(base_dir),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=_subprocess_env(base_dir),
                **kwargs,
            )
    except Exception as exc:  # noqa: BLE001 - 启动失败统一转成可读错误
        _session_pop(_LAUNCH_KEY, None)
        _unlink_quiet(log_path)
        _set_flash("error", "下载更新失败", _spawn_error_message(exc))
        return False
    launch["proc"] = proc
    return True


# --------------------------------------------------------------------------- session_state 小工具


def _session_get(key: str) -> Any:
    try:
        return st.session_state.get(key)
    except Exception:
        return None


def _session_set(key: str, value: Any) -> None:
    try:
        st.session_state[key] = value
    except Exception:
        pass


def _session_pop(key: str, default: Any = None) -> Any:
    try:
        return st.session_state.pop(key, default)
    except Exception:
        return default


def _set_flash(kind: str, title: str, message: str, icon: str | None = None) -> None:
    _session_set(
        _FLASH_KEY,
        {"kind": kind, "title": title, "message": message, "icon": icon},
    )


def _pop_flash() -> dict[str, Any] | None:
    flash = _session_pop(_FLASH_KEY, None)
    return flash if isinstance(flash, Mapping) else None


def _render_flash() -> None:
    flash = _pop_flash()
    if not flash:
        return
    kind = flash.get("kind")
    title = _coerce_text(flash.get("title"))
    message = _coerce_text(flash.get("message"))
    icon = flash.get("icon") if isinstance(flash.get("icon"), str) else None
    if not message:
        return
    if kind == "error":
        st.error(message, title=title or "操作失败", icon=icon or ":material/error:")
    elif kind == "warning":
        st.warning(message, title=title or None, icon=icon or ":material/warning:")
    elif kind == "success":
        st.success(message, title=title or None, icon=icon or ":material/check_circle:")
    else:
        st.info(message, title=title or None, icon=icon or ":material/info:")


# --------------------------------------------------------------------------- 启动/下载状态跟踪


def _state_mtime_ns(root: Path) -> int:
    try:
        return (Path(root) / STATE_REL).stat().st_mtime_ns
    except OSError:
        return 0


def _state_age_seconds(root: Path) -> float | None:
    try:
        return max(0.0, time.time() - (Path(root) / STATE_REL).stat().st_mtime)
    except OSError:
        return None


def _forget_launch(launch: Any, *, cleanup_log: bool = False) -> None:
    _session_pop(_LAUNCH_KEY, None)
    if cleanup_log and isinstance(launch, Mapping):
        log = launch.get("log")
        if isinstance(log, str) and log:
            _unlink_quiet(Path(log))


def _launch_failure_message(launch: Mapping[str, Any]) -> str:
    log = launch.get("log")
    text = _read_text_quiet(Path(log)) if isinstance(log, str) and log else ""
    payload = _extract_json(text)
    if isinstance(payload, dict):
        error = _coerce_text(payload.get("error"))
        if error:
            return error
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        return f"下载进程未能启动：{lines[-1][:240]}"
    return "下载进程未能启动（可能缺少更新器或运行环境异常），请稍后重试。"


def _marker_exited(launch: Mapping[str, Any]) -> bool:
    proc = launch.get("proc")
    if proc is None:
        return True
    try:
        return proc.poll() is not None
    except Exception:
        return True


def _launch_fresh(launch: Mapping[str, Any]) -> bool:
    at = launch.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return False
    return (time.time() - float(at)) <= LAUNCH_GUARD_SECONDS


def _launch_in_flight(root: Path) -> bool:
    """是否有一个刚启动、还在等更新器写 state 的下载进程（无副作用，不弹提示）。"""

    launch = _session_get(_LAUNCH_KEY)
    if not isinstance(launch, Mapping):
        return False
    if not _launch_fresh(launch):
        return False
    if _state_mtime_ns(root) != launch.get("mtime"):
        return False
    return not _marker_exited(launch)


def _launch_pending(root: Path) -> bool:
    """渲染时调用：判断是否仍处于「刚点下载、子进程尚未写 state」的启动窗口。

    有副作用：进程提前退出或超过宽限期时清理 session_state 的启动标记；
    若进程退出但 state 完全没变，用日志里的原因弹一次错误提示。
    """

    launch = _session_get(_LAUNCH_KEY)
    if not isinstance(launch, Mapping):
        return False
    unchanged = _state_mtime_ns(root) == launch.get("mtime")
    fresh = _launch_fresh(launch)
    exited = _marker_exited(launch)
    if exited:
        if unchanged:
            message = _launch_failure_message(launch)
            _forget_launch(launch, cleanup_log=True)
            _set_flash("error", "下载更新失败", message)
            return False
        _forget_launch(launch, cleanup_log=True)
        return False
    if not fresh or not unchanged:
        _forget_launch(launch, cleanup_log=True)
        return False
    return True


# --------------------------------------------------------------------------- 事件处理


def _handle_check(root: Path) -> None:
    with st.spinner("正在检查更新…"):
        ok, message = run_check(root=root)
    if ok:
        st.rerun()
    state = load_state(root)
    if _error_reflected(state, message):
        st.rerun()
    _set_flash("error", "检查更新失败", message or "检查更新失败，请稍后重试。")
    st.rerun()


def _handle_start_download(root: Path, *, allow_restart: bool = False) -> None:
    state = load_state(root)
    if _launch_in_flight(root):
        _set_flash("info", "正在启动下载", "下载进程正在启动，请稍候…")
        st.rerun()
    if not allow_restart and state["download"]["status"] == "downloading":
        _set_flash("info", "更新正在下载", "更新已经在下载中，请等待当前下载完成。")
        st.rerun()
    if not update_configured(root):
        _set_flash(
            "error",
            "无法下载更新",
            "尚未配置更新源，无法下载更新。请先在 config/update.json 中配置 manifest_url。",
        )
        st.rerun()
    _spawn_stage(root)
    st.rerun()


# --------------------------------------------------------------------------- 渲染


def _render_last_apply(state: Mapping[str, Any]) -> None:
    info = describe_last_apply(state.get("last_apply"))
    if info is None:
        return
    message = _coerce_text(info.get("message"))
    title = _coerce_text(info.get("title"))
    kind = info.get("kind")
    if not message:
        return
    if kind == "success":
        st.success(message, title=title or None, icon=":material/check_circle:")
    elif kind == "rolled_back":
        st.warning(message, title=title or None, icon=":material/undo:")
    else:
        st.error(message, title=title or "更新安装失败", icon=":material/error:")


def _render_error_status(root: Path, status: Mapping[str, Any], *, configured: bool) -> None:
    scope = status.get("scope")
    message = _coerce_text(status.get("message")) or "请稍后重试。"
    if scope == "download":
        st.error(message, title="下载更新失败", icon=":material/error:")
        st.caption("可以点击下方按钮重新下载；数据与已暂存的旧版本不受影响。")
        if configured:
            if st.button("重新下载", key="update_retry_download_btn", icon=":material/download:"):
                _handle_start_download(root, allow_restart=True)
        else:
            st.info(
                "尚未配置更新源，暂时无法重新下载。请先在 config/update.json 中配置 manifest_url。",
                title="尚未配置更新源",
                icon=":material/cloud_off:",
            )
    else:
        st.error(message, title="检查更新失败", icon=":material/error:")
        st.caption("请检查网络连接或更新源配置后重试；已有数据与已暂存的更新不会受影响。")


def _render_available(root: Path, state: Mapping[str, Any], status: Mapping[str, Any]) -> None:
    version = _coerce_version(status.get("version")) or _coerce_version(state.get("latest_version"))
    notes = _coerce_text(state.get("latest_notes"))
    app_size = state.get("app_size")
    runtime_size = state.get("runtime_size")
    with st.container(border=True, key="update_available_card"):
        st.markdown(f"#### 发现新版本 {format_version(version)}" if version else "#### 发现新版本")
        current = format_version(state.get("current_version"))
        if current and version:
            st.markdown(f"当前版本 {current}，可升级到 {format_version(version)}。")
        else:
            st.markdown("更新源上有可用的新版本。")
        if notes:
            st.markdown("**更新说明**")
            st.markdown(notes)
        meta: list[str] = []
        if app_size is not None:
            meta.append(f"应用更新包约 {format_size(app_size)}")
        if state.get("needs_runtime"):
            if runtime_size is not None:
                meta.append(f"需同时更新运行环境，约 {format_size(runtime_size)}")
            else:
                meta.append("需同时更新运行环境")
        if meta:
            st.caption(" · ".join(meta))
        st.caption("点击「下载更新」后会在后台下载并校验更新包，期间可以继续使用看板。")
        if st.button("下载更新", key="update_download_btn", icon=":material/download:", type="primary"):
            _handle_start_download(root)


def _render_full_package(root: Path, state: Mapping[str, Any], status: Mapping[str, Any]) -> None:
    version = _coerce_version(status.get("version")) or _coerce_version(state.get("latest_version"))
    with st.container(border=True, key="update_full_package_card"):
        st.markdown(f"#### 发现新版本 {format_version(version)}" if version else "#### 发现新版本")
        st.warning(
            "此次更新需要下载完整安装包（运行环境或启动器不兼容，无法在应用内下载更新）。"
            "请到更新源或发布页下载完整安装包并运行安装；你的看板数据会保留。",
            title="需要完整安装包",
            icon=":material/inventory_2:",
        )
        if state.get("latest_notes"):
            st.markdown("**更新说明**")
            st.markdown(_coerce_text(state.get("latest_notes")))
        if state.get("app_size") is not None:
            st.caption(f"完整安装包约 {format_size(state.get('app_size'))}")
        st.button(
            "下载更新",
            key="update_download_btn",
            icon=":material/download:",
            disabled=True,
            help="此次更新需要完整安装包，无法在应用内下载",
        )


def _render_up_to_date(state: Mapping[str, Any], current_version: str) -> None:
    with st.container(border=True, key="update_up_to_date_card"):
        st.markdown("#### 已是最新版本")
        st.markdown(f"当前版本 {format_version(current_version)} 已是最新，无需更新。")


def _render_staged(
    root: Path,
    state: Mapping[str, Any],
    status: Mapping[str, Any],
    *,
    repo: Any = None,
) -> None:
    pending_version = _coerce_version(status.get("version"))
    if not pending_version:
        st.error("未找到待安装的更新信息，请重新检查更新后再下载。", title="更新信息缺失", icon=":material/error:")
        return
    display = format_version(pending_version)
    latest_version = _coerce_version(state.get("latest_version"))
    with st.container(border=True, key="update_staged_card"):
        st.markdown(f"#### 更新已就绪：{display}")
        st.markdown(
            f"{display} 已下载完成并通过校验，重启应用后会自动安装。"
            "安装失败会自动回滚到当前版本，看板数据不会丢失。"
        )
        if compare_semver(latest_version, pending_version) == 1:
            st.info(
                f"更新源已有更新的版本 {format_version(latest_version)}。"
                f"本次将先安装已暂存的 {display}；完成后可再次检查更新，继续升级到 "
                f"{format_version(latest_version)}。",
                title="有更新的版本可用",
                icon=":material/new_releases:",
            )

        st.markdown("**重启并安装**")
        alive: bool | None = _worker_alive(repo) if repo is not None else None
        reason = restart_block_reason(repo=repo, worker_alive=alive)
        disabled = reason is not None
        help_text = {
            "worker_alive": "刷新任务正在运行，结束后即可重启更新",
            "worker_unknown": "无法确认刷新任务状态，暂时无法重启更新",
            "not_launcher": "当前不是通过启动器启动的，无法在应用内自动重启安装",
        }.get(reason or "")
        clicked = st.button(
            f"重启并更新 {display}",
            key="update_restart_btn",
            icon=":material/restart_alt:",
            type="primary",
            disabled=disabled,
            help=help_text,
        )

        if reason == "worker_alive":
            st.info(
                "检测到刷新任务正在运行。请等待刷新结束后再重启更新，以免中断正在进行的刷新；"
                "更新包已保留，不会丢失。",
                title="暂时无法重启更新",
                icon=":material/hourglass_top:",
            )
        elif reason == "worker_unknown":
            st.info(
                "暂时无法确认刷新任务是否在运行。为避免中断刷新，请稍候重试。",
                title="暂时无法重启更新",
                icon=":material/hourglass_top:",
            )
        elif reason == "not_launcher":
            st.info(
                "当前不是通过启动器（start.bat / 启动.bat 或 launcher）启动的，无法在应用内自动重启安装。"
                "请关闭本应用后重新运行启动器完成更新；已下载的更新会保留。",
                title="无法在应用内重启",
                icon=":material/info:",
            )

        if clicked and not disabled:
            current_alive: bool | None = _worker_alive(repo) if repo is not None else None
            current_reason = restart_block_reason(repo=repo, worker_alive=current_alive)
            if current_reason is not None:
                message = {
                    "worker_alive": "刷新任务刚刚开始运行，请等刷新结束后再重启更新。",
                    "not_launcher": "当前不是通过启动器启动的，无法在应用内重启安装。",
                    "worker_unknown": "暂时无法确认刷新任务状态，请稍候重试。",
                }.get(current_reason, "当前状态不允许重启更新，请稍候重试。")
                _set_flash("warning", "暂时无法重启更新", message)
            else:
                try:
                    request_restart(root=root, version=pending_version)
                except Exception as exc:  # noqa: BLE001 - 写请求失败转成可读提示
                    detail = str(exc).strip()
                    _set_flash(
                        "error",
                        "无法请求重启",
                        f"写入重启请求失败：{detail[:200]}" if detail else "写入重启请求失败，请稍后重试。",
                    )
                else:
                    _set_flash(
                        "success",
                        "已请求重启并更新",
                        f"正在重启应用…已请求重启并安装 {display}，看板会短暂中断后自动恢复；"
                        "若页面没有自动刷新，请稍候手动刷新。",
                    )
            st.rerun()

        request = load_restart_request(root)
        if request is not None:
            requested_at = format_time(request.get("requested_at"))
            request_version = format_version(request.get("version"))
            text = f"已请求重启并安装 {request_version}。" if request_version else "已请求重启并等待启动器处理。"
            if requested_at:
                text = f"已请求重启并安装 {request_version}（{requested_at}）。" if request_version else f"已请求重启（{requested_at}）。"
            st.caption(text + "如果应用没有自动重启，可再次点击按钮。")
        st.caption("重启时看板会短暂中断；安装期间请勿关闭启动器窗口。")


@st.fragment(run_every=POLL_INTERVAL)
def _download_progress_fragment(*, repo: Any = None, current_version: str | None = None) -> None:
    """下载中只刷新本区域（每秒）；下载结束/失败时整页 rerun 交给外层状态卡。"""

    root = update_root()
    state = load_state(root)
    pending = load_pending(root)
    launching = _launch_pending(root)
    download = state["download"]
    if not launching and download["status"] != "downloading":
        if download["status"] == "done" and pending is not None:
            _set_flash(
                "success",
                "更新已下载",
                f"{format_version(pending['version'])} 已下载并通过校验，重启后即可安装。",
            )
        st.rerun(scope="app")
        return

    percent = 0 if launching else _coerce_percent(download.get("percent"))
    message = "正在启动下载进程…" if launching else (_coerce_text(download.get("message")) or "正在下载更新…")
    with st.container(border=True, key="update_downloading_card"):
        st.markdown("#### 正在下载更新")
        st.progress(percent, text=f"{message}（{percent}%）")
        st.caption(
            "下载完成后会自动校验并暂存更新包，随后出现「重启并更新」按钮。"
            "下载期间可以继续使用其他页面，但请不要关闭应用。"
        )
        if not launching:
            age = _state_age_seconds(root)
            if age is not None and age > STALE_DOWNLOAD_SECONDS:
                st.warning(
                    f"下载进度已有 {int(age)} 秒没有更新，下载进程可能已经中断。"
                    "可以尝试重新开始下载；若仍无进展，请关闭应用后重新启动再试。",
                    title="下载似乎已停滞",
                    icon=":material/hourglass_empty:",
                )
                if st.button(
                    "重新开始下载",
                    key="update_restart_download_btn",
                    icon=":material/restart_alt:",
                ):
                    _handle_start_download(root, allow_restart=True)


def render_update_panel(repo: Any = None, *, current_version: str | None = None) -> None:
    """在「数据与设置」页渲染「软件更新」区域（检查、下载中轮询、暂存、重启、结果）。"""

    root = update_root()
    resolved_current = _resolve_current_version(current_version)
    state = load_state(root)
    pending = load_pending(root)
    config = load_update_config(root)
    configured = bool(config["configured"])
    launching = _launch_pending(root)  # 可能消耗启动标记并写入 flash
    status = derive_update_status(state, pending, configured=configured, launching=launching)
    code = status["code"]

    st.markdown("#### 软件更新")
    st.caption(
        f"当前版本 {format_version(resolved_current)} · 更新渠道 {config['channel']} · "
        f"更新源 {config['manifest_url'] or '尚未配置'}"
    )
    _render_flash()
    _render_last_apply(state)

    busy = code == "downloading"
    head_left, head_right = st.columns([1, 3], vertical_alignment="center")
    with head_left:
        check_clicked = st.button(
            "检查更新",
            key="update_check_btn",
            icon=":material/refresh:",
            disabled=busy or not configured,
            help=(
                "更新正在下载，完成或失败后才能再次检查。"
                if busy
                else ("尚未配置更新源" if not configured else "从更新源检查是否有新版本")
            ),
        )
    with head_right:
        st.caption(_check_summary(state, configured=configured))

    if check_clicked:
        _handle_check(root)

    if code == "downloading":
        _download_progress_fragment(repo=repo, current_version=resolved_current)
        return
    if code == "unconfigured":
        st.info(
            "尚未配置更新源。请在 config/update.json 中填写更新清单地址（manifest_url）后重新打开本页，"
            "或向管理员索取完整安装包手动升级。",
            title="尚未配置更新源",
            icon=":material/cloud_off:",
        )
        return
    if code == "unknown":
        with st.container(border=True, key="update_unknown_card"):
            st.markdown("#### 检查更新")
            st.caption("尚未检查更新。点击上方「检查更新」从更新源获取最新版本信息。")
        return
    if code == "error":
        _render_error_status(root, status, configured=configured)
        return
    if code == "requires_full_package":
        _render_full_package(root, state, status)
        return
    if code == "available":
        _render_available(root, state, status)
        return
    if code == "up_to_date":
        _render_up_to_date(state, resolved_current)
        return
    if code == "staged_ready":
        _render_staged(root, state, status, repo=repo)
        return
    # 理论上不会到这里；保守给出可操作提示而不是空白。
    st.info("暂无可显示的更新状态。请点击「检查更新」重试。", title="更新状态未知", icon=":material/info:")


__all__ = [
    "CHECK_TIMEOUT_SECONDS",
    "LAUNCHER_MARKER",
    "LAUNCHED_BY_ENV",
    "POLL_INTERVAL",
    "compare_semver",
    "default_state",
    "derive_update_status",
    "describe_last_apply",
    "format_size",
    "format_time",
    "format_version",
    "is_launcher_managed",
    "load_pending",
    "load_restart_request",
    "load_state",
    "load_update_config",
    "render_update_panel",
    "request_restart",
    "restart_block_reason",
    "run_check",
    "update_configured",
    "update_root",
]
