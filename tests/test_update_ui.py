"""v0.3.0「软件更新」UI 的测试：纯 helper + Streamlit AppTest 状态渲染。

AppTest 用例全部跑在临时 ``RANKWATCH_HOME``（复制仓库 ``config/``）与临时
``RANKWATCH_DATA_DIR`` 上，不访问网络、不写仓库根的 ``.update/``、不需要真实
``bootstrap/updater_cli.py``（检查/下载流程用临时 home 里的假 CLI 驱动）。
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from streamlit.testing.v1 import AppTest  # noqa: E402

from rankwatch import update_ui  # noqa: E402
from rankwatch import worker as worker_mod  # noqa: E402

APP_PATH = SRC / "rankwatch" / "app.py"
MANIFEST_URL = "https://updates.example.test/manifest.json"
LAUNCHER_ENV = {update_ui.LAUNCHED_BY_ENV: update_ui.LAUNCHER_MARKER}
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DONE_DOWNLOAD = {"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None}

_FAKE_UPDATER_CLI = """\
import json
import os
import sys
import time
from pathlib import Path

root = Path(os.environ["RANKWATCH_HOME"])
update_dir = root / ".update"
update_dir.mkdir(parents=True, exist_ok=True)
mode = sys.argv[1] if len(sys.argv) > 1 else ""

if mode == "check":
    payload = json.loads((update_dir / "fake-check.json").read_text(encoding="utf-8"))
    (update_dir / "state.json").write_text(
        json.dumps(payload["state"], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("fake updater log: check finished")
    print(json.dumps(payload["stdout"], ensure_ascii=False))
    sys.exit(0)

if mode == "stage":
    state = json.loads((update_dir / "state.json").read_text(encoding="utf-8"))
    state["download"] = {
        "status": "downloading",
        "percent": 30,
        "message": "正在下载更新包…",
        "error": None,
    }
    (update_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    time.sleep(0.4)
    state["download"] = {
        "status": "done",
        "percent": 100,
        "message": "更新已下载完成，等待重启安装",
        "error": None,
    }
    (update_dir / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (update_dir / "pending.json").write_text(
        json.dumps(
            {"schema": 1, "version": "0.4.0", "needs_runtime": True},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(json.dumps({"ok": True, "version": "0.4.0", "already_staged": False}))
    sys.exit(0)

print(json.dumps({"ok": False, "error": "unknown mode"}))
sys.exit(2)
"""


# --------------------------------------------------------------------------- fixtures / helpers


def _state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema": 1,
        "state": "available",
        "last_checked_at": "2026-12-23T02:00:31Z",
        "last_check_ok": True,
        "last_error": None,
        "current_version": "0.3.0",
        "latest_version": "0.4.0",
        "latest_notes": "本次更新：\n- 新增软件更新\n- 修复若干问题",
        "update_available": True,
        "app_size": 152523,
        "runtime_size": 113903402,
        "needs_runtime": True,
        "requires_full_package": False,
        "download": {"status": "idle", "percent": 0, "message": "", "error": None},
        "last_apply": {"ok": None, "rolled_back": False, "version": None, "error": None, "at": None},
    }
    base.update(overrides)
    return base


def _pending(version: str = "0.4.0", **overrides: Any) -> dict[str, Any]:
    base = {"schema": 1, "version": version, "needs_runtime": True, "staged_at": "2026-12-23T02:01:00Z"}
    base.update(overrides)
    return base


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_home(
    tmp_path: Path,
    *,
    state: dict[str, Any] | None = None,
    pending: dict[str, Any] | None = None,
    configured: bool = True,
    manifest_url: str = MANIFEST_URL,
    with_cli: bool = False,
) -> Path:
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "config", home / "config", dirs_exist_ok=True)
    _write_json(
        home / "config" / "update.json",
        {
            "schema": 1,
            "manifest_url": manifest_url if configured else "",
            "channel": "stable",
            "auto_check": True,
        },
    )
    if state is not None:
        _write_json(home / ".update" / "state.json", state)
    if pending is not None:
        _write_json(home / ".update" / "pending.json", pending)
    if with_cli:
        cli = home / "bootstrap" / "updater_cli.py"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text(_FAKE_UPDATER_CLI, encoding="utf-8")
    return home


def _use_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    data = home.parent / "data"
    data.mkdir(exist_ok=True)
    monkeypatch.setenv("RANKWATCH_HOME", str(home))
    monkeypatch.setenv("RANKWATCH_DATA_DIR", str(data))
    monkeypatch.delenv("RANKWATCH_LAUNCHED_BY", raising=False)
    monkeypatch.delenv("RANKWATCH_UPDATE_URL", raising=False)
    return data


def _open_data_page(monkeypatch: pytest.MonkeyPatch, home: Path) -> AppTest:
    at = AppTest.from_file(str(APP_PATH), default_timeout=60)
    at.run()
    _assert_no_exception(at)
    at.sidebar.radio[0].set_value("数据与设置").run()
    _assert_no_exception(at)
    return at


def _assert_no_exception(at: AppTest) -> None:
    assert not at.exception, [getattr(exc, "value", str(exc)) for exc in at.exception]


def _find_button(at: AppTest, key: str):
    for button in at.button:
        if getattr(button, "key", None) == key:
            return button
    return None


def _button_keys(at: AppTest) -> list[str]:
    return [getattr(button, "key", "") for button in at.button]


def _values(elements: Any) -> list[str]:
    return [str(getattr(element, "value", "") or "") for element in elements]


def _titles(elements: Any) -> list[str]:
    return [str(getattr(getattr(element, "proto", None), "title", "") or "") for element in elements]


def _joined(elements: Any) -> str:
    return "\n".join(_values(elements))


def _markdown(at: AppTest) -> str:
    return _joined(at.markdown)


def _captions(at: AppTest) -> str:
    return _joined(at.caption)


def _message_with_title(elements: Any, title: str) -> str:
    """返回指定 title 的消息正文；找不到则返回空串。"""
    for element, element_title in zip(elements, _titles(elements)):
        if element_title == title:
            return str(getattr(element, "value", "") or "")
    return ""


def _install_fake_cli(root: Path, body: str) -> Path:
    cli = root / "bootstrap" / "updater_cli.py"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text(textwrap.dedent(body), encoding="utf-8")
    return cli


def _wait_until(predicate, *, timeout: float = 20.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# --------------------------------------------------------------------------- 纯 helper：格式化与比较


def test_format_helpers() -> None:
    assert update_ui.format_version("0.3.1") == "v0.3.1"
    assert update_ui.format_version("v0.4.0") == "v0.4.0"
    assert update_ui.format_version(" 0.4.0 ") == "v0.4.0"
    assert update_ui.format_version("") == ""
    assert update_ui.format_version(None) == ""

    assert update_ui.format_size(0) == "0 B"
    assert update_ui.format_size(512) == "512 B"
    assert update_ui.format_size(1024) == "1.00 KB"
    assert update_ui.format_size(152523) == "149 KB"
    assert update_ui.format_size(113903402) == "109 MB"
    assert update_ui.format_size(5 * 1024**3) == "5.00 GB"
    assert update_ui.format_size(None) == "—"
    assert update_ui.format_size(-1) == "—"
    assert update_ui.format_size("not-a-number") == "—"
    assert update_ui.format_size(True) == "—"

    assert update_ui.format_time("2026-12-23T02:00:31Z").startswith("2026-12-23 ")
    assert update_ui.format_time(None) == ""
    assert update_ui.format_time("not-a-date") == "not-a-date"


def test_compare_semver() -> None:
    assert update_ui.compare_semver("0.4.0", "0.3.1") == 1
    assert update_ui.compare_semver("0.3.0", "0.3.0") == 0
    assert update_ui.compare_semver("0.3.1", "0.4.0") == -1
    assert update_ui.compare_semver("v0.10.0", "0.9.0") == 1
    assert update_ui.compare_semver("0.3", "0.3.0") == 0
    assert update_ui.compare_semver("bad", "0.3.0") is None
    assert update_ui.compare_semver("0.3.0", None) is None


def test_update_root_prefers_rankwatch_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RANKWATCH_HOME", str(tmp_path / "elsewhere"))
    assert update_ui.update_root() == tmp_path / "elsewhere"
    monkeypatch.delenv("RANKWATCH_HOME", raising=False)
    assert update_ui.update_root() == REPO_ROOT
    assert update_ui.update_root() == Path(update_ui.__file__).resolve().parents[2]


# --------------------------------------------------------------------------- 纯 helper：读取 state / pending / config


def test_load_state_missing_or_corrupt_falls_back_to_defaults(tmp_path: Path) -> None:
    missing = update_ui.load_state(tmp_path)
    assert missing["last_checked_at"] is None
    assert missing["update_available"] is False
    assert missing["latest_version"] is None
    assert missing["download"] == {"status": "idle", "percent": 0, "message": "", "error": None}
    assert missing["last_check_ok"] is None
    assert missing["current_version"] == update_ui._PACKAGE_VERSION
    assert update_ui.derive_update_status(missing)["code"] == "unknown"
    assert update_ui.load_pending(tmp_path) is None
    assert update_ui.load_restart_request(tmp_path) is None

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / ".update").mkdir()
    (corrupt / ".update" / "state.json").write_text("{ not json", encoding="utf-8")
    (corrupt / ".update" / "pending.json").write_text("[1, 2, 3]", encoding="utf-8")
    (corrupt / ".update" / "restart.request").write_text("garbage", encoding="utf-8")
    corrupt_state = update_ui.load_state(corrupt)
    assert corrupt_state["update_available"] is False
    assert update_ui.derive_update_status(corrupt_state)["code"] == "unknown"
    assert update_ui.load_pending(corrupt) is None
    assert update_ui.load_restart_request(corrupt) is None


def test_load_state_normalizes_fields_and_keeps_unknown_keys(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".update" / "state.json",
        {
            "schema": 1,
            "state": "available",
            "last_checked_at": " 2026-12-23T02:00:31Z ",
            "last_check_ok": "true",
            "current_version": "",
            "latest_version": " 0.4.0 ",
            "update_available": "yes",
            "app_size": 152523,
            "runtime_size": -5,
            "needs_runtime": 0,
            "download": {"status": "WEIRD", "percent": 150, "message": 123, "error": None},
            "last_apply": {"ok": "false", "rolled_back": "no", "version": "0.4.0", "error": " boom "},
            "custom_debug": {"keep": True},
        },
    )
    state = update_ui.load_state(tmp_path)
    assert state["last_checked_at"] == "2026-12-23T02:00:31Z"
    assert state["last_check_ok"] is True
    assert state["current_version"] == update_ui._PACKAGE_VERSION  # 空字符串回退到包版本
    assert state["latest_version"] == "0.4.0"
    assert state["update_available"] is True
    assert state["app_size"] == 152523
    assert state["runtime_size"] is None  # 负数视为非法
    assert state["needs_runtime"] is False
    assert state["download"] == {"status": "idle", "percent": 100, "message": "", "error": None}
    assert state["last_apply"]["ok"] is False
    assert state["last_apply"]["error"] == "boom"
    assert state["custom_debug"] == {"keep": True}


def test_load_state_accepts_cli_available_key_as_fallback(tmp_path: Path) -> None:
    _write_json(tmp_path / ".update" / "state.json", {"available": True, "latest_version": "0.4.0"})
    state = update_ui.load_state(tmp_path)
    assert state["update_available"] is True
    # state 文件没有 state 字段时，derive 依据 update_available 判定为 available
    assert update_ui.derive_update_status(state)["code"] == "available"


def test_load_state_percent_clamped(tmp_path: Path) -> None:
    _write_json(tmp_path / ".update" / "state.json", {"download": {"status": "downloading", "percent": -5}})
    assert update_ui.load_state(tmp_path)["download"]["percent"] == 0
    _write_json(tmp_path / ".update" / "state.json", {"download": {"status": "downloading", "percent": 999}})
    assert update_ui.load_state(tmp_path)["download"]["percent"] == 100


def test_load_pending_and_restart_request(tmp_path: Path) -> None:
    _write_json(tmp_path / ".update" / "pending.json", {"version": " 0.4.0 ", "needs_runtime": 1, "staged_at": " t "})
    pending = update_ui.load_pending(tmp_path)
    assert pending is not None
    assert pending["version"] == "0.4.0"
    assert pending["needs_runtime"] is True
    assert pending["staged_at"] == "t"

    _write_json(tmp_path / ".update" / "pending.json", {"needs_runtime": True})
    assert update_ui.load_pending(tmp_path) is None  # 没有版本号视为没有待安装更新

    _write_json(tmp_path / ".update" / "restart.request", {"requested_at": "2026-12-23T02:05:00Z", "version": "0.4.0"})
    request = update_ui.load_restart_request(tmp_path)
    assert request == {"requested_at": "2026-12-23T02:05:00Z", "version": "0.4.0"}

    _write_json(tmp_path / ".update" / "restart.request", {})
    assert update_ui.load_restart_request(tmp_path) is None


def test_load_update_config_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.delenv("RANKWATCH_UPDATE_URL", raising=False)
    monkeypatch.delenv("RANKWATCH_DATA_DIR", raising=False)

    # 1) 都没有 → 未配置
    cfg = update_ui.load_update_config(root)
    assert cfg == {"manifest_url": "", "channel": "stable", "auto_check": True, "configured": False}
    assert update_ui.update_configured(root) is False

    # 2) 仓库 config/update.json
    _write_json(root / "config" / "update.json", {"manifest_url": "https://root.example/m.json", "channel": "beta", "auto_check": False})
    cfg = update_ui.load_update_config(root)
    assert cfg == {"manifest_url": "https://root.example/m.json", "channel": "beta", "auto_check": False, "configured": True}

    # 3) 数据目录 config/update.json 覆盖仓库配置
    data_dir = tmp_path / "data"
    _write_json(data_dir / "config" / "update.json", {"manifest_url": "https://data.example/m.json", "channel": "stable"})
    monkeypatch.setenv("RANKWATCH_DATA_DIR", str(data_dir))
    cfg = update_ui.load_update_config(root)
    assert cfg["manifest_url"] == "https://data.example/m.json"
    assert cfg["channel"] == "stable"
    assert cfg["auto_check"] is False  # 数据目录未提供 auto_check，沿用仓库值

    # 4) 环境变量只覆盖 manifest_url
    monkeypatch.setenv("RANKWATCH_UPDATE_URL", "https://env.example/m.json")
    cfg = update_ui.load_update_config(root)
    assert cfg["manifest_url"] == "https://env.example/m.json"
    assert cfg["channel"] == "stable"
    assert cfg["configured"] is True


# --------------------------------------------------------------------------- 纯 helper：派生状态


@pytest.mark.parametrize(
    ("label", "state", "pending", "kwargs", "expected_code"),
    [
        (
            "launching-wins",
            _state(download={"status": "error", "percent": 0, "message": "", "error": "x"}),
            _pending(),
            {"launching": True},
            "downloading",
        ),
        (
            "downloading-wins-over-pending",
            _state(download={"status": "downloading", "percent": 37, "message": "正在下载更新包…", "error": None}),
            _pending(),
            {},
            "downloading",
        ),
        ("pending-done-is-staged", _state(download=_DONE_DOWNLOAD), _pending(), {}, "staged_ready"),
        (
            "staged-wins-even-if-newer-latest",
            _state(latest_version="0.5.0", update_available=True, download=_DONE_DOWNLOAD),
            _pending("0.4.0"),
            {},
            "staged_ready",
        ),
        (
            "staged-wins-over-unconfigured",
            _state(download=_DONE_DOWNLOAD),
            _pending(),
            {"configured": False},
            "staged_ready",
        ),
        (
            "pending-without-done-not-staged",
            _state(download={"status": "idle", "percent": 0, "message": "", "error": None}),
            _pending(),
            {},
            "available",
        ),
        (
            "pending-with-error-is-download-error",
            _state(download={"status": "error", "percent": 0, "message": "下载或校验失败", "error": "boom"}),
            _pending(),
            {},
            "error",
        ),
        ("unconfigured-wins-over-check-error", _state(state="error", update_available=False, last_check_ok=False, last_error="x"), None, {"configured": False}, "unconfigured"),
        (
            "download-error-wins-over-check-error",
            _state(state="error", update_available=False, last_check_ok=False, last_error="check broke", download={"status": "error", "percent": 0, "message": "", "error": "download broke"}),
            None,
            {},
            "error",
        ),
        (
            "check-error",
            _state(state="error", update_available=False, last_check_ok=False, last_error="连接超时"),
            None,
            {},
            "error",
        ),
        (
            "check-failed-without-error-message",
            _state(state="available", update_available=True, last_check_ok=False, last_error=None),
            None,
            {},
            "error",
        ),
        (
            "requires-full-package",
            _state(state="requires_full_package", update_available=False, requires_full_package=True),
            None,
            {},
            "requires_full_package",
        ),
        ("available", _state(), None, {}, "available"),
        ("up-to-date", _state(state="up_to_date", update_available=False, latest_version="0.3.0"), None, {}, "up_to_date"),
        ("empty-state-is-unknown", {}, None, {}, "unknown"),
    ],
)
def test_derive_update_status_matrix(label: str, state: dict[str, Any], pending: dict[str, Any] | None, kwargs: dict[str, Any], expected_code: str) -> None:
    status = update_ui.derive_update_status(state, pending, **kwargs)
    assert status["code"] == expected_code, f"{label}: {status}"


def test_derive_update_status_details() -> None:
    launching = update_ui.derive_update_status(_state(), None, launching=True)
    assert launching["starting"] is True
    assert launching["percent"] == 0
    assert "正在启动下载进程" in launching["message"]

    downloading = update_ui.derive_update_status(
        _state(download={"status": "downloading", "percent": 37, "message": "正在下载更新包…", "error": None})
    )
    assert downloading["starting"] is False
    assert downloading["percent"] == 37
    assert downloading["message"] == "正在下载更新包…"
    assert downloading["version"] == "0.4.0"

    staged = update_ui.derive_update_status(_state(latest_version="0.5.0", download=_DONE_DOWNLOAD), _pending("0.4.0"))
    assert staged["version"] == "0.4.0"  # 按钮显示 pending.version 而不是 latest
    assert staged["latest_version"] == "0.5.0"

    download_error = update_ui.derive_update_status(
        _state(download={"status": "error", "percent": 0, "message": "下载或校验失败", "error": "sha256 不匹配"})
    )
    assert download_error["scope"] == "download"
    assert download_error["title"] == "下载更新失败"
    assert download_error["message"] == "sha256 不匹配"

    check_error = update_ui.derive_update_status(
        _state(state="error", update_available=False, last_check_ok=False, last_error="连接超时")
    )
    assert check_error["scope"] == "check"
    assert check_error["title"] == "检查更新失败"
    assert check_error["message"] == "连接超时"


# --------------------------------------------------------------------------- 纯 helper：last_apply / worker guard


def test_describe_last_apply() -> None:
    assert update_ui.describe_last_apply(None) is None
    assert update_ui.describe_last_apply({"ok": None}) is None

    ok = update_ui.describe_last_apply({"ok": True, "rolled_back": False, "version": "0.4.0", "at": "2026-12-23T02:00:31Z"})
    assert ok is not None
    assert ok["kind"] == "success"
    assert ok["title"] == "更新安装成功"
    assert "更新 v0.4.0 已成功安装。" in ok["message"]

    rolled = update_ui.describe_last_apply(
        {"ok": False, "rolled_back": True, "version": "0.4.0", "to_version": "0.3.0", "error": "健康检查失败"}
    )
    assert rolled is not None
    assert rolled["kind"] == "rolled_back"
    assert rolled["title"] == "更新已回滚"
    assert "已自动回滚到 v0.3.0" in rolled["message"]
    assert "健康检查失败" in rolled["message"]

    rolled_plain = update_ui.describe_last_apply({"ok": False, "rolled_back": True})
    assert rolled_plain is not None
    assert "原版本" in rolled_plain["message"]
    assert "原因" not in rolled_plain["message"]

    failed = update_ui.describe_last_apply({"ok": False, "rolled_back": False, "version": "0.4.0", "error": "权限不足"})
    assert failed is not None
    assert failed["kind"] == "error"
    assert failed["title"] == "更新安装失败"
    assert "更新安装失败" in failed["message"] or "安装失败" in failed["message"]
    assert "权限不足" in failed["message"]


def test_restart_block_reason_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    # 非启动器拉起：无论 worker 状态如何都不允许应用内重启
    assert update_ui.restart_block_reason(environ={}) == "not_launcher"
    assert update_ui.restart_block_reason(environ={}, worker_alive=False) == "not_launcher"
    assert update_ui.is_launcher_managed({}) is False

    # 启动器拉起 + 显式 worker 状态
    assert update_ui.is_launcher_managed(LAUNCHER_ENV) is True
    assert update_ui.restart_block_reason(environ=LAUNCHER_ENV, worker_alive=True) == "worker_alive"
    assert update_ui.restart_block_reason(environ=LAUNCHER_ENV, worker_alive=False) is None

    # 启动器拉起但没有 repo 也没有 worker_alive：无法确认 → 保守阻止
    assert update_ui.restart_block_reason(environ=LAUNCHER_ENV) == "worker_unknown"

    # 有 repo 时走 repo/worker.is_worker_alive
    monkeypatch.setattr(worker_mod, "is_worker_alive", lambda repo: False)
    assert update_ui._worker_alive(object()) is False
    assert update_ui.restart_block_reason(repo=object(), environ=LAUNCHER_ENV) is None

    monkeypatch.setattr(worker_mod, "is_worker_alive", lambda repo: True)
    assert update_ui.restart_block_reason(repo=object(), environ=LAUNCHER_ENV) == "worker_alive"

    # 拿不到 repo / 检查抛异常：保守视为存活，宁可不重启
    assert update_ui._worker_alive(None) is True

    def _boom(repo: Any) -> bool:
        raise RuntimeError("db 已关闭")

    monkeypatch.setattr(worker_mod, "is_worker_alive", _boom)
    assert update_ui._worker_alive(object()) is True
    assert update_ui.restart_block_reason(repo=object(), environ=LAUNCHER_ENV) == "worker_alive"


# --------------------------------------------------------------------------- 纯 helper：重启请求 / JSON 解析 / run_check


def test_request_restart_writes_only_request_file(tmp_path: Path) -> None:
    state_before = _state()
    _write_json(tmp_path / ".update" / "state.json", state_before)
    _write_json(tmp_path / ".update" / "pending.json", _pending("0.4.0"))
    state_bytes = (tmp_path / ".update" / "state.json").read_bytes()

    path = update_ui.request_restart(tmp_path, "0.4.0")
    assert path == tmp_path / ".update" / "restart.request"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload) == {"requested_at", "version"}
    assert payload["version"] == "0.4.0"
    assert ISO_UTC_RE.match(payload["requested_at"]), payload["requested_at"]
    assert (tmp_path / ".update" / "state.json").read_bytes() == state_bytes
    assert update_ui.load_pending(tmp_path) == _pending("0.4.0")
    assert not list((tmp_path / ".update").glob(".restart.request.tmp-*"))

    # version 缺省时取 pending.json 的版本；requested_at 可显式指定
    update_ui.request_restart(tmp_path, requested_at="2026-12-23T03:00:00Z")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {"requested_at": "2026-12-23T03:00:00Z", "version": "0.4.0"}

    # 先写 restart.request 再写 pending 也一样（version 显式传入）
    other = tmp_path / "other"
    other.mkdir()
    update_ui.request_restart(other, "0.5.0")
    assert json.loads((other / ".update" / "restart.request").read_text(encoding="utf-8"))["version"] == "0.5.0"


def test_request_restart_requires_version(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        update_ui.request_restart(tmp_path)
    _write_json(tmp_path / ".update" / "pending.json", {"needs_runtime": True})
    with pytest.raises(ValueError):
        update_ui.request_restart(tmp_path)
    assert not (tmp_path / ".update" / "restart.request").exists()


def test_extract_json_variants() -> None:
    assert update_ui._extract_json('{"ok": true, "state": "available"}') == {"ok": True, "state": "available"}
    pretty = json.dumps({"ok": True, "state": "available", "latest_notes": "多行\n说明", "nested": {"a": 1}}, ensure_ascii=False, indent=2)
    assert update_ui._extract_json("2026-12-23 INFO 开始检查\n" + pretty + "\n2026-12-23 INFO 完成") == {
        "ok": True,
        "state": "available",
        "latest_notes": "多行\n说明",
        "nested": {"a": 1},
    }
    assert update_ui._extract_json('log line\n{"ok": true, "error": "x"}\ntrailing') == {"ok": True, "error": "x"}
    assert update_ui._extract_json("no json here") is None
    assert update_ui._extract_json("[1, 2, 3]") is None
    assert update_ui._extract_json("") is None
    assert update_ui._extract_json(None) is None
    assert update_ui._extract_json('broken {"ok": tru') is None


def test_run_check_missing_cli_reports_safely(tmp_path: Path) -> None:
    ok, message = update_ui.run_check(tmp_path)
    assert ok is False
    assert "未找到更新器脚本" in message
    assert "bootstrap/updater_cli.py" in message
    assert not (tmp_path / ".update" / "state.json").exists()


def test_run_check_parses_success_payload_without_touching_state(tmp_path: Path) -> None:
    _write_json(tmp_path / ".update" / "state.json", _state(state="up_to_date", update_available=False, latest_version="0.3.0"))
    before = (tmp_path / ".update" / "state.json").read_bytes()
    _install_fake_cli(
        tmp_path,
        """
        import json, sys
        print("log line before json")
        print(json.dumps({"ok": True, "available": True, "state": "available", "current_version": "0.3.0", "latest_version": "0.4.0", "error": None, "notes": "更新说明：\\n- 新功能"}, ensure_ascii=False))
        sys.exit(0)
        """,
    )
    assert update_ui.run_check(tmp_path) == (True, "")
    assert (tmp_path / ".update" / "state.json").read_bytes() == before


def test_run_check_requires_full_package_is_success(tmp_path: Path) -> None:
    _install_fake_cli(
        tmp_path,
        """
        import json, sys
        print(json.dumps({"ok": True, "available": True, "state": "requires_full_package", "latest_version": "0.4.0", "error": None, "requires_full_package": True}))
        sys.exit(0)
        """,
    )
    assert update_ui.run_check(tmp_path) == (True, "")


def test_run_check_reads_error_from_json_even_when_exit_zero(tmp_path: Path) -> None:
    _install_fake_cli(
        tmp_path,
        """
        import json, sys
        print(json.dumps({"ok": False, "available": False, "state": "error", "error": "无法连接更新源：DNS 解析失败"}, ensure_ascii=False))
        sys.exit(0)
        """,
    )
    ok, message = update_ui.run_check(tmp_path)
    assert ok is False
    assert message == "无法连接更新源：DNS 解析失败"


def test_run_check_nonzero_exit_without_json_reports_last_stderr_line(tmp_path: Path) -> None:
    _install_fake_cli(
        tmp_path,
        """
        import sys
        print("stdout line")
        print("Traceback: 更新器崩了", file=sys.stderr)
        sys.exit(3)
        """,
    )
    ok, message = update_ui.run_check(tmp_path)
    assert ok is False
    assert "退出码 3" in message
    assert "更新器崩了" in message


def test_run_check_nonzero_exit_with_json_error_uses_error(tmp_path: Path) -> None:
    _install_fake_cli(
        tmp_path,
        """
        import json, sys
        print(json.dumps({"ok": False, "state": "error", "error": "权限不足"}, ensure_ascii=False))
        sys.exit(4)
        """,
    )
    ok, message = update_ui.run_check(tmp_path)
    assert (ok, message) == (False, "权限不足")


def test_run_check_falls_back_to_state_when_stdout_has_no_json(tmp_path: Path) -> None:
    _write_json(tmp_path / ".update" / "state.json", _state(state="up_to_date", update_available=False, latest_version="0.3.0"))
    _install_fake_cli(tmp_path, "import sys\nprint('updater wrote state but stdout got polluted')\nsys.exit(0)\n")
    assert update_ui.run_check(tmp_path) == (True, "")

    # stdout 无 JSON 且 state 里也没有任何检查痕迹 → 明确失败而不是假装成功
    empty = tmp_path / "empty"
    empty.mkdir()
    _install_fake_cli(empty, "import sys\nprint('nothing useful')\nsys.exit(0)\n")
    ok, message = update_ui.run_check(empty)
    assert ok is False
    assert "没有返回可识别的检查结果" in message


def test_run_check_timeout(tmp_path: Path) -> None:
    _install_fake_cli(tmp_path, "import time\ntime.sleep(10)\n")
    started = time.monotonic()
    ok, message = update_ui.run_check(tmp_path, timeout=0.2)
    elapsed = time.monotonic() - started
    assert ok is False
    assert "超时" in message
    assert elapsed < 8.0  # 不会被 stub 的 10 秒拖住


# --------------------------------------------------------------------------- AppTest：数据与设置页的软件更新 tab


def _prepare(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **home_kwargs: Any) -> Path:
    home = _make_home(tmp_path, **home_kwargs)
    _use_home(monkeypatch, home)
    return home


def test_app_update_tab_is_present_with_four_tabs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=_state())
    at = _open_data_page(monkeypatch, home)
    assert len(at.tabs) == 4
    labels = [getattr(tab, "label", "") for tab in at.tabs]
    assert labels[-1] == "软件更新"
    assert labels[:3] == ["🗂 数据与备份", "📜 刷新历史与日志", "📚 分类字典"]
    assert "#### 软件更新" in _markdown(at)
    # 现有数据页功能仍在（备份按钮 + 备份区）
    assert _find_button(at, "data_backup_btn") is not None
    assert "备份" in _markdown(at)


def test_app_update_buttons_use_material_icons_not_emoji(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=_state())
    at = _open_data_page(monkeypatch, home)
    update_buttons = [b for b in at.button if getattr(b, "key", "").startswith("update_")]
    assert update_buttons, "软件更新区应至少渲染按钮"
    for button in update_buttons:
        icon = str(getattr(button.proto, "icon", "") or "")
        assert icon.startswith(":material/"), f"{button.key} 应使用 Material 图标，实际: {icon!r}"
        assert all(ord(ch) < 0x1F000 for ch in button.label), f"按钮文案不应含 emoji: {button.label!r}"


def test_app_unconfigured_shows_friendly_notice_and_disables_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=_state(), configured=False)
    at = _open_data_page(monkeypatch, home)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is True
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_restart_btn") is None
    assert "尚未配置更新源" in _message_with_title(at.info, "尚未配置更新源")
    assert "config/update.json" in _markdown(at) + _joined(at.info)
    assert "更新源 尚未配置" in _captions(at)
    assert not at.error
    assert not at.exception


def test_app_unknown_state_before_first_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=None)
    at = _open_data_page(monkeypatch, home)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
    assert "#### 检查更新" in _markdown(at)
    assert "尚未检查更新" in _markdown(at) + _captions(at)
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_restart_btn") is None
    assert not at.error


def test_app_available_renders_version_notes_sizes_and_download_button(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=_state(), configured=True)
    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 发现新版本 v0.4.0" in md
    assert "当前版本 v0.3.0，可升级到 v0.4.0。" in md
    assert "**更新说明**" in md
    assert "本次更新：" in md and "- 新增软件更新" in md and "- 修复若干问题" in md
    captions = _captions(at)
    assert "当前版本 v0.3.0 · 更新渠道 stable · 更新源 " + MANIFEST_URL in captions
    assert "上次检查：" in captions and "发现新版本 v0.4.0" in captions
    assert "应用更新包约 149 KB · 需同时更新运行环境，约 109 MB" in captions
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is False
    assert download.label == "下载更新"
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
    assert _find_button(at, "update_restart_btn") is None
    assert not at.error and not at.exception


def test_app_up_to_date_card(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(
        state="up_to_date",
        update_available=False,
        latest_version="0.3.0",
        latest_notes="",
        needs_runtime=False,
        last_apply={"ok": True, "rolled_back": False, "version": "0.3.0", "error": None, "at": "2026-12-23T02:00:31Z"},
    )
    home = _prepare(monkeypatch, tmp_path, state=state)
    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 已是最新版本" in md
    assert "当前版本 v0.3.0 已是最新，无需更新。" in md
    assert "已是最新版本" in _captions(at)
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_restart_btn") is None
    # last_apply 成功横幅
    assert "更新安装成功" in _titles(at.success)
    assert "更新 v0.3.0 已成功安装" in _message_with_title(at.success, "更新安装成功")
    assert not at.error


def test_app_requires_full_package_disables_download_and_explains(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(
        state="requires_full_package",
        update_available=False,
        requires_full_package=True,
        needs_runtime=True,
        latest_notes="重要更新：需要完整安装包。",
    )
    home = _prepare(monkeypatch, tmp_path, state=state)
    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 发现新版本 v0.4.0" in md
    assert "**更新说明**" in md and "重要更新：需要完整安装包。" in md
    warning_text = _message_with_title(at.warning, "需要完整安装包")
    assert "完整安装包" in warning_text and "看板数据会保留" in warning_text
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is True
    assert _find_button(at, "update_restart_btn") is None
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
    assert not at.error and not at.exception


def test_app_check_error_card(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(
        state="error",
        update_available=False,
        last_check_ok=False,
        last_error="无法连接更新源：DNS 解析失败",
        last_checked_at="2026-12-23T02:10:00Z",
    )
    home = _prepare(monkeypatch, tmp_path, state=state)
    at = _open_data_page(monkeypatch, home)
    errors = _titles(at.error)
    assert "检查更新失败" in errors
    assert "无法连接更新源：DNS 解析失败" in _message_with_title(at.error, "检查更新失败")
    assert "检查失败" in _captions(at)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
    assert _find_button(at, "update_download_btn") is None
    assert not at.exception


def test_app_download_error_shows_retry_button(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(
        download={"status": "error", "percent": 0, "message": "下载或校验失败", "error": "sha256 校验不匹配，请重试"},
    )
    home = _prepare(monkeypatch, tmp_path, state=state, with_cli=True)
    at = _open_data_page(monkeypatch, home)
    assert "下载更新失败" in _titles(at.error)
    assert "sha256 校验不匹配，请重试" in _message_with_title(at.error, "下载更新失败")
    assert "检查更新失败" not in _titles(at.error)
    retry = _find_button(at, "update_retry_download_btn")
    assert retry is not None and retry.disabled is False and retry.label == "重新下载"
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_restart_btn") is None
    assert not at.exception


def test_app_rolled_back_banner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(
        state="up_to_date",
        update_available=False,
        latest_version="0.3.0",
        last_apply={
            "ok": False,
            "rolled_back": True,
            "version": "0.4.0",
            "to_version": "0.3.0",
            "error": "健康检查未通过",
            "at": "2026-12-23T02:00:31Z",
        },
    )
    home = _prepare(monkeypatch, tmp_path, state=state)
    at = _open_data_page(monkeypatch, home)
    assert "更新已回滚" in _titles(at.warning)
    text = _message_with_title(at.warning, "更新已回滚")
    assert "已自动回滚到 v0.3.0" in text and "健康检查未通过" in text
    assert "#### 已是最新版本" in _markdown(at)  # 回滚后仍显示当前版本状态
    assert not at.error and not at.exception


def test_app_downloading_shows_progress_and_disables_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(download={"status": "downloading", "percent": 42, "message": "正在下载更新包…", "error": None})
    home = _prepare(monkeypatch, tmp_path, state=state, with_cli=True)
    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 正在下载更新" in md
    progress = at.get("progress")
    assert len(progress) == 1
    assert progress[0].value == 42
    assert "（42%）" in progress[0].proto.text and "正在下载更新包…" in progress[0].proto.text
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is True
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_restart_btn") is None
    assert not at.error and not at.exception


def test_app_staged_ready_restart_click_writes_request_when_launcher_and_worker_dead(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = _state(download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None})
    home = _prepare(monkeypatch, tmp_path, state=state, pending=_pending("0.4.0"))
    monkeypatch.setenv("RANKWATCH_LAUNCHED_BY", "launcher")
    monkeypatch.setattr(worker_mod, "is_worker_alive", lambda repo: False)

    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 更新已就绪：v0.4.0" in md
    assert "v0.4.0 已下载完成并通过校验" in md
    restart = _find_button(at, "update_restart_btn")
    assert restart is not None
    assert restart.disabled is False
    assert restart.label == "重启并更新 v0.4.0"
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_check_btn") is not None and _find_button(at, "update_check_btn").disabled is False
    assert "重启时看板会短暂中断" in _captions(at)
    state_bytes = (home / ".update" / "state.json").read_bytes()
    pending_bytes = (home / ".update" / "pending.json").read_bytes()
    assert not (home / ".update" / "restart.request").exists()

    restart.click().run()
    _assert_no_exception(at)

    request_path = home / ".update" / "restart.request"
    assert request_path.exists()
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert set(payload) == {"requested_at", "version"}
    assert payload["version"] == "0.4.0"
    assert ISO_UTC_RE.match(payload["requested_at"])
    # 只读 state/pending：点击重启不改写它们
    assert (home / ".update" / "state.json").read_bytes() == state_bytes
    assert (home / ".update" / "pending.json").read_bytes() == pending_bytes

    # 成功提示 + 已请求重启的说明
    assert "已请求重启并更新" in _titles(at.success)
    assert "已请求重启并安装 v0.4.0" in _message_with_title(at.success, "已请求重启并更新")
    assert "已请求重启并安装 v0.4.0" in _captions(at)
    assert not at.error


def test_app_staged_ready_blocked_when_not_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None})
    home = _prepare(monkeypatch, tmp_path, state=state, pending=_pending("0.4.0"))
    monkeypatch.delenv("RANKWATCH_LAUNCHED_BY", raising=False)
    monkeypatch.setattr(worker_mod, "is_worker_alive", lambda repo: False)

    at = _open_data_page(monkeypatch, home)
    assert "#### 更新已就绪：v0.4.0" in _markdown(at)
    restart = _find_button(at, "update_restart_btn")
    assert restart is not None
    assert restart.disabled is True
    assert restart.label == "重启并更新 v0.4.0"
    assert "无法在应用内重启" in _titles(at.info)
    assert "启动器" in _message_with_title(at.info, "无法在应用内重启")
    assert "已下载的更新会保留" in _message_with_title(at.info, "无法在应用内重启")
    assert not (home / ".update" / "restart.request").exists()
    assert not at.error and not at.exception


def test_app_staged_ready_blocked_when_worker_alive_and_shows_pending_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 更新源已有更新的 0.5.0，但 pending 是 0.4.0：按钮显示并安装 pending 的 0.4.0
    state = _state(
        latest_version="0.5.0",
        latest_notes="0.5.0 更新说明",
        download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None},
    )
    home = _prepare(monkeypatch, tmp_path, state=state, pending=_pending("0.4.0"))
    monkeypatch.setenv("RANKWATCH_LAUNCHED_BY", "launcher")
    monkeypatch.setattr(worker_mod, "is_worker_alive", lambda repo: True)

    at = _open_data_page(monkeypatch, home)
    md = _markdown(at)
    assert "#### 更新已就绪：v0.4.0" in md
    restart = _find_button(at, "update_restart_btn")
    assert restart is not None
    assert restart.disabled is True
    assert restart.label == "重启并更新 v0.4.0"  # pending.version，而不是 latest 0.5.0
    assert "暂时无法重启更新" in _titles(at.info)
    assert "检测到刷新任务正在运行" in _message_with_title(at.info, "暂时无法重启更新")
    newer_text = _message_with_title(at.info, "有更新的版本可用")
    assert "v0.5.0" in newer_text and "v0.4.0" in newer_text
    assert not (home / ".update" / "restart.request").exists()
    assert not at.error and not at.exception


def test_app_staged_ready_with_existing_restart_request_shows_caption(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state(download={"status": "done", "percent": 100, "message": "更新已下载完成，等待重启安装", "error": None})
    home = _prepare(monkeypatch, tmp_path, state=state, pending=_pending("0.4.0"))
    _write_json(home / ".update" / "restart.request", {"requested_at": "2026-12-23T02:05:00Z", "version": "0.4.0"})
    at = _open_data_page(monkeypatch, home)
    captions = _captions(at)
    assert "已请求重启并安装 v0.4.0" in captions
    assert "如果应用没有自动重启，可再次点击按钮" in captions
    # 非 launcher：按钮仍禁用，但已有请求的说明仍展示
    restart = _find_button(at, "update_restart_btn")
    assert restart is not None and restart.disabled is True
    assert not at.exception


# --------------------------------------------------------------------------- AppTest：检查 / 下载 / 重启 的交互流程


def test_app_check_button_runs_cli_and_renders_available(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=None, with_cli=True)
    available_state = _state()
    _write_json(
        home / ".update" / "fake-check.json",
        {
            "state": available_state,
            "stdout": {
                "ok": True,
                "available": True,
                "state": "available",
                "current_version": "0.3.0",
                "latest_version": "0.4.0",
                "notes": "本次更新：\n- 新增软件更新\n- 修复若干问题",
                "error": None,
                "app_size": 152523,
                "runtime_size": 113903402,
                "needs_runtime": True,
                "requires_full_package": False,
                "channel": "stable",
            },
        },
    )
    at = _open_data_page(monkeypatch, home)
    assert "尚未检查更新" in _markdown(at) + _captions(at)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False

    check.click().run()
    _assert_no_exception(at)
    assert json.loads((home / ".update" / "state.json").read_text(encoding="utf-8"))["state"] == "available"
    md = _markdown(at)
    assert "#### 发现新版本 v0.4.0" in md
    assert "当前版本 v0.3.0，可升级到 v0.4.0。" in md
    assert "本次更新：" in md and "- 新增软件更新" in md
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is False
    assert "上次检查：" in _captions(at) and "发现新版本 v0.4.0" in _captions(at)
    assert not at.error and not at.exception


def test_app_check_failure_renders_error_card(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=None, with_cli=True)
    failed_state = _state(
        state="error",
        update_available=False,
        last_check_ok=False,
        last_error="无法连接更新源：DNS 解析失败",
        last_checked_at="2026-12-23T02:10:00Z",
        latest_version=None,
        latest_notes="",
        app_size=None,
        runtime_size=None,
        needs_runtime=False,
    )
    _write_json(
        home / ".update" / "fake-check.json",
        {
            "state": failed_state,
            "stdout": {
                "ok": False,
                "available": False,
                "state": "error",
                "current_version": "0.3.0",
                "latest_version": None,
                "error": "无法连接更新源：DNS 解析失败",
            },
        },
    )
    at = _open_data_page(monkeypatch, home)
    check = _find_button(at, "update_check_btn")
    assert check is not None
    check.click().run()
    _assert_no_exception(at)
    assert "检查更新失败" in _titles(at.error)
    assert "无法连接更新源：DNS 解析失败" in _message_with_title(at.error, "检查更新失败")
    assert "检查失败" in _captions(at)
    assert _find_button(at, "update_download_btn") is None
    assert _find_button(at, "update_retry_download_btn") is None
    # 出错后仍可重试
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False


def test_app_download_button_spawns_background_stage_and_reaches_staged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=_state(), with_cli=True)
    at = _open_data_page(monkeypatch, home)
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is False

    download.click().run()
    _assert_no_exception(at)

    # 点击后立即返回，不阻塞在下载上：要么还在「正在启动下载进程」，要么已进入下载中/已就绪
    md = _markdown(at)
    progress = at.get("progress")
    assert "#### 正在下载更新" in md or "#### 更新已就绪：v0.4.0" in md, md[-500:]
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is True  # 下载期间禁用重复检查/下载
    assert _find_button(at, "update_download_btn") is None

    def _staged() -> bool:
        pending = home / ".update" / "pending.json"
        if not pending.exists():
            return False
        try:
            state = json.loads((home / ".update" / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return state.get("download", {}).get("status") == "done"

    assert _wait_until(_staged, timeout=25.0), "后台 stage 子进程应在宽限期内写出 pending + done"
    pending = json.loads((home / ".update" / "pending.json").read_text(encoding="utf-8"))
    assert pending["version"] == "0.4.0"

    # 等子进程退出后重新运行页面（模拟轮询后的整页刷新），应看到「已就绪」
    at.run()
    _assert_no_exception(at)
    at.sidebar.radio[0].set_value("数据与设置").run()
    _assert_no_exception(at)
    md = _markdown(at)
    assert "#### 更新已就绪：v0.4.0" in md
    restart = _find_button(at, "update_restart_btn")
    assert restart is not None
    assert restart.label == "重启并更新 v0.4.0"
    assert restart.disabled is True  # 未由 launcher 启动
    assert _find_button(at, "update_download_btn") is None
    assert "无法在应用内重启" in _titles(at.info)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
    assert not at.error and not at.exception


def test_app_download_without_updater_cli_reports_error_safely(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _state()
    home = _prepare(monkeypatch, tmp_path, state=state, with_cli=False)
    state_bytes = (home / ".update" / "state.json").read_bytes()
    at = _open_data_page(monkeypatch, home)
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is False

    download.click().run()
    _assert_no_exception(at)
    assert "下载更新失败" in _titles(at.error)
    text = _message_with_title(at.error, "下载更新失败")
    assert "未找到更新器脚本" in text and "bootstrap/updater_cli.py" in text
    # 失败不影响已有状态与按钮：state 未被改写、无 pending、可再次尝试
    assert (home / ".update" / "state.json").read_bytes() == state_bytes
    assert not (home / ".update" / "pending.json").exists()
    assert "#### 发现新版本 v0.4.0" in _markdown(at)
    download = _find_button(at, "update_download_btn")
    assert download is not None and download.disabled is False


def test_app_check_without_updater_cli_reports_error_safely(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _prepare(monkeypatch, tmp_path, state=None, with_cli=False)
    at = _open_data_page(monkeypatch, home)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False

    check.click().run()
    _assert_no_exception(at)
    assert "检查更新失败" in _titles(at.error)
    text = _message_with_title(at.error, "检查更新失败")
    assert "未找到更新器脚本" in text and "bootstrap/updater_cli.py" in text
    assert not (home / ".update" / "state.json").exists()
    # 未配置 state 仍保持「尚未检查」状态卡，按钮可用
    assert "#### 检查更新" in _markdown(at)
    check = _find_button(at, "update_check_btn")
    assert check is not None and check.disabled is False
