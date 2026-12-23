"""Tests for ``bootstrap/updater_cli.py`` (offline, self-contained).

Two layers:

* in-process ``main(argv)`` tests with monkeypatched ``updater.*`` collaborators:
  argument plumbing, JSON / human output, exit codes and error mapping;
* a handful of subprocess runs of the real CLI (script and ``-m`` entry points):
  end-to-end ``check --json`` / ``status --json`` and human failure output.

Every test writes only below ``tmp_path``: the autouse fixture clears
``RANKWATCH_*`` / proxy variables and turns ``updater.get_root()`` into a hard
failure unless a test explicitly stubs it, so the project root can never be
used as an install root by accident.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bootstrap import updater, updater_cli

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = PROJECT_ROOT / "bootstrap" / "updater_cli.py"
OLD_VERSION = "0.2.0"
NEW_VERSION = "0.3.0"
MANIFEST_URL = "https://updates.example.invalid/shower-rank/manifest.json"

_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


# ===========================================================================
# Isolation / helpers
# ===========================================================================


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    """Never inherit update config / proxies; never fall back to the repo root."""
    for name in list(os.environ):
        if name.startswith("RANKWATCH_") or name in _PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")

    def _forbidden(*_args: Any, **_kwargs: Any) -> Path:
        raise AssertionError(
            "test called updater.get_root() without --root/RANKWATCH_HOME; "
            "it would fall back to the real project root"
        )

    monkeypatch.setattr(updater, "get_root", _forbidden)


class _Recorder:
    """Callable collaborator double: records calls, returns a value or raises."""

    def __init__(self, result: Any = None, exc: BaseException | None = None):
        self.result = result
        self.exc = exc
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc
        return self.result

    @property
    def call(self) -> tuple[tuple[Any, ...], dict[str, Any]]:
        assert len(self.calls) == 1, f"expected exactly one call, got {len(self.calls)}"
        return self.calls[0]


def _run(capsys, argv: list[str]) -> tuple[int, str, str]:
    """Run ``main(argv)`` in-process and return (rc, stdout, stderr) with \\n newlines."""
    rc = updater_cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out.replace("\r\n", "\n"), captured.err.replace("\r\n", "\n")


def _fake_check(**overrides: Any) -> updater.UpdateCheck:
    base: dict[str, Any] = {
        "state": "available",
        "current_version": OLD_VERSION,
        "latest_version": NEW_VERSION,
        "notes": "",
        "published_at": "2026-01-01T00:00:00Z",
        "available": True,
        "update_available": True,
        "error": None,
        "app_size": 123,
        "runtime_size": None,
        "needs_runtime": False,
        "requires_full_package": False,
        "channel": "stable",
        "manifest_url": MANIFEST_URL,
    }
    base.update(overrides)
    return updater.UpdateCheck(**base)


def _make_root(tmp_path: Path, *, manifest_url: str = "") -> Path:
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(OLD_VERSION + "\n", encoding="utf-8")
    (root / "config" / "update.json").write_text(
        json.dumps(
            {"schema": 1, "manifest_url": manifest_url, "channel": "stable", "auto_check": True}
        ),
        encoding="utf-8",
    )
    return root


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _script_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in list(env):
        if name.startswith("RANKWATCH_") or name in _PROXY_VARS:
            env.pop(name, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


def _run_script(
    *args: str,
    root: Path | None = None,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    extra = dict(extra_env or {})
    if root is not None:
        extra["RANKWATCH_HOME"] = str(root)
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(cwd or PROJECT_ROOT),
        env=_script_env(extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )


# ===========================================================================
# 1. Parser / root resolution / JSON printing
# ===========================================================================


def test_parser_requires_a_subcommand(capsys):
    with pytest.raises(SystemExit) as excinfo:
        updater_cli.main([])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage" in captured.err.lower()
    assert "check" in captured.err and "rollback" in captured.err


def test_parser_rejects_unknown_subcommand(capsys):
    with pytest.raises(SystemExit) as excinfo:
        updater_cli.main(["frobnicate"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid choice" in captured.err.lower()


def test_parser_defaults_for_check_and_stage():
    parser = updater_cli.build_parser()
    for command, func in (("check", updater_cli._cmd_check), ("stage", updater_cli._cmd_stage)):
        ns = parser.parse_args([command])
        assert ns.command == command
        assert ns.func is func
        assert ns.root is None
        assert ns.json is False
        assert ns.manifest_url is None
        assert ns.keys_dir is None
        assert ns.timeout == updater.DEFAULT_TIMEOUT
        assert ns.timeout == 5.0


def test_parser_defaults_for_status_apply_rollback():
    parser = updater_cli.build_parser()

    status = parser.parse_args(["status"])
    assert status.func is updater_cli._cmd_status
    assert status.json is False

    apply_ns = parser.parse_args(["apply"])
    assert apply_ns.func is updater_cli._cmd_apply
    assert apply_ns.json is False
    assert apply_ns.force is False

    rollback_ns = parser.parse_args(["rollback"])
    assert rollback_ns.func is updater_cli._cmd_rollback
    assert rollback_ns.json is False
    assert rollback_ns.reason is None


def test_parser_accepts_typical_flag_combinations():
    parser = updater_cli.build_parser()
    ns = parser.parse_args(
        [
            "--root",
            "/tmp/x",
            "check",
            "--json",
            "--manifest-url",
            MANIFEST_URL,
            "--keys-dir",
            "/tmp/keys",
            "--timeout",
            "2.5",
        ]
    )
    assert ns.root == "/tmp/x"
    assert ns.json is True
    assert ns.manifest_url == MANIFEST_URL
    assert ns.keys_dir == "/tmp/keys"
    assert ns.timeout == 2.5

    # --root is a global option: after the subcommand argparse must reject it.
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["check", "--root", "/tmp/x"])
    assert excinfo.value.code == 2


def test_root_prefers_explicit_path_and_resolves_it(tmp_path):
    root = tmp_path / "install"
    (root / "sub").mkdir(parents=True)
    args = SimpleNamespace(root=str(root / "sub" / ".."))
    assert updater_cli._root(args) == root.resolve()
    assert updater_cli._root(SimpleNamespace(root=str(root))) == root.resolve()


def test_root_expands_user_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    resolved = updater_cli._root(SimpleNamespace(root="~/installs/shower-rank"))
    assert resolved == (home / "installs" / "shower-rank").resolve()
    assert resolved.is_absolute()


def test_root_falls_back_to_updater_get_root_when_omitted_or_empty(tmp_path, monkeypatch):
    root = tmp_path / "from-env"
    root.mkdir()
    monkeypatch.setattr(updater, "get_root", lambda: root)
    assert updater_cli._root(SimpleNamespace(root=None)) == root
    assert updater_cli._root(SimpleNamespace(root="")) == root


def test_print_json_keeps_unicode_readable_and_ends_with_newline(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(notes="修复若干问题，新增功能 ✨", latest_version=NEW_VERSION)
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check", "--json"])

    assert rc == 0
    assert err == ""
    assert out.endswith("\n")
    assert out.endswith("}\n")
    assert "修复若干问题，新增功能 ✨" in out
    assert "\\u4fee" not in out  # ensure_ascii=False
    assert json.loads(out)["notes"] == "修复若干问题，新增功能 ✨"
    # indent=2 pretty printing is used for the UI/operator-facing output.
    assert '\n  "state": "available"' in out


# ===========================================================================
# 2. check
# ===========================================================================


def test_check_json_forwards_all_flags_to_perform_check(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    keys_dir = tmp_path / "keys"
    fake = _fake_check(notes="更新说明", manifest_url=MANIFEST_URL)
    perform_check = _Recorder(result=fake)
    monkeypatch.setattr(updater, "perform_check", perform_check)

    rc, out, err = _run(
        capsys,
        [
            "--root",
            str(root),
            "check",
            "--json",
            "--manifest-url",
            MANIFEST_URL,
            "--keys-dir",
            str(keys_dir),
            "--timeout",
            "3.5",
        ],
    )

    assert rc == 0
    assert err == ""
    assert json.loads(out) == fake.to_dict()
    args, kwargs = perform_check.call
    assert args == (root.resolve(),)
    assert kwargs == {
        "manifest_url": MANIFEST_URL,
        "keys_dir": keys_dir,
        "timeout": 3.5,
    }


def test_check_json_defaults_pass_none_and_default_timeout(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="not_configured",
        latest_version=None,
        published_at=None,
        available=False,
        update_available=False,
        app_size=None,
        manifest_url=None,
    )
    perform_check = _Recorder(result=fake)
    monkeypatch.setattr(updater, "perform_check", perform_check)

    rc, out, err = _run(capsys, ["--root", str(root), "check", "--json"])

    assert rc == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["state"] == "not_configured"
    assert payload["available"] is False
    assert payload["update_available"] is False
    assert payload["latest_version"] is None
    args, kwargs = perform_check.call
    assert args == (root.resolve(),)
    assert kwargs == {"manifest_url": None, "keys_dir": None, "timeout": 5.0}


def test_check_json_exit_zero_on_error_state(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="error",
        latest_version=None,
        available=False,
        update_available=False,
        error="更新清单签名校验失败",
        app_size=None,
        manifest_url=None,
    )
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check", "--json"])

    assert rc == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["state"] == "error"
    assert payload["error"] == "更新清单签名校验失败"
    assert "ok" not in payload  # raw UpdateCheck.to_dict(), not the {ok, error} envelope


def test_check_human_available_prints_version_and_notes(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(notes="修复若干问题\n新增功能")
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == f"发现新版本 {NEW_VERSION}（当前 {OLD_VERSION}）\n修复若干问题\n新增功能\n"
    assert "{" not in out


def test_check_human_available_without_notes_prints_only_header(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=_fake_check(notes="")))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == f"发现新版本 {NEW_VERSION}（当前 {OLD_VERSION}）\n"


def test_check_human_up_to_date(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="up_to_date",
        available=False,
        update_available=False,
        latest_version=NEW_VERSION,
    )
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == f"已是最新版本（{OLD_VERSION}）\n"


def test_check_human_not_configured(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="not_configured",
        latest_version=None,
        published_at=None,
        available=False,
        update_available=False,
        app_size=None,
        manifest_url=None,
    )
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == "尚未配置更新源，请填写 config/update.json 的 manifest_url。\n"


def test_check_human_requires_full_package(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="requires_full_package",
        available=False,
        update_available=True,
        needs_runtime=True,
        requires_full_package=True,
        latest_version=NEW_VERSION,
    )
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == f"发现新版本 {NEW_VERSION}，但需要下载完整安装包（运行时或启动器不兼容）。\n"


def test_check_human_error_state_prints_error_and_exits_zero(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    fake = _fake_check(
        state="error",
        latest_version=None,
        available=False,
        update_available=False,
        error="更新清单下载失败：connection refused",
        app_size=None,
        manifest_url=None,
    )
    monkeypatch.setattr(updater, "perform_check", _Recorder(result=fake))

    rc, out, err = _run(capsys, ["--root", str(root), "check"])

    assert rc == 0
    assert err == ""
    assert out == "检查更新失败：更新清单下载失败：connection refused\n"


# ===========================================================================
# 3. stage
# ===========================================================================


def test_stage_json_success_merges_ok_flag_and_forwards_flags(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    keys_dir = tmp_path / "keys"
    result = {"version": NEW_VERSION, "needs_runtime": False, "staged_at": "2026-01-01T00:00:00Z"}
    stage_update = _Recorder(result=result)
    monkeypatch.setattr(updater, "stage_update", stage_update)

    rc, out, err = _run(
        capsys,
        [
            "--root",
            str(root),
            "stage",
            "--json",
            "--manifest-url",
            MANIFEST_URL,
            "--keys-dir",
            str(keys_dir),
            "--timeout",
            "7",
        ],
    )

    assert rc == 0
    assert err == ""
    assert json.loads(out) == {"ok": True, **result}
    args, kwargs = stage_update.call
    assert args == (root.resolve(),)
    assert kwargs == {"manifest_url": MANIFEST_URL, "keys_dir": keys_dir, "timeout": 7.0}


def test_stage_json_already_staged_payload_keeps_flag(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    result = {"version": NEW_VERSION, "needs_runtime": True, "already_staged": True}
    monkeypatch.setattr(updater, "stage_update", _Recorder(result=result))

    rc, out, err = _run(capsys, ["--root", str(root), "stage", "--json"])

    assert rc == 0
    assert err == ""
    payload = json.loads(out)
    assert payload == {"ok": True, "version": NEW_VERSION, "needs_runtime": True, "already_staged": True}


def test_stage_json_defaults_pass_none_keys_dir_and_default_timeout(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    stage_update = _Recorder(result={"version": NEW_VERSION, "needs_runtime": False})
    monkeypatch.setattr(updater, "stage_update", stage_update)

    rc, out, err = _run(capsys, ["--root", str(root), "stage", "--json"])

    assert rc == 0
    assert err == ""
    assert json.loads(out)["ok"] is True
    args, kwargs = stage_update.call
    assert args == (root.resolve(),)
    assert kwargs == {"manifest_url": None, "keys_dir": None, "timeout": 5.0}


def test_stage_human_success_prints_version(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    result = {"version": NEW_VERSION, "needs_runtime": False, "staged_at": "2026-01-01T00:00:00Z"}
    monkeypatch.setattr(updater, "stage_update", _Recorder(result=result))

    rc, out, err = _run(capsys, ["--root", str(root), "stage"])

    assert rc == 0
    assert err == ""
    assert out == f"已下载并校验更新 {NEW_VERSION}，等待重启安装。\n"


def test_stage_update_error_in_json_mode_is_parseable_stdout(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "stage_update",
        _Recorder(exc=updater.UpdateError("SHA-256 校验失败：实际 abc，清单 def")),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "stage", "--json"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": "SHA-256 校验失败：实际 abc，清单 def"}


def test_stage_human_update_error_writes_stderr_only(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "stage_update",
        _Recorder(exc=updater.PackageError("应用包 VERSION（0.1.0）与清单版本（0.3.0）不一致")),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "stage"])

    assert rc == 1
    assert out == ""
    assert err == "下载更新失败：应用包 VERSION（0.1.0）与清单版本（0.3.0）不一致\n"


def test_stage_catches_unexpected_exception_as_parseable_json(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(updater, "stage_update", _Recorder(exc=ValueError("boom")))

    rc, out, err = _run(capsys, ["--root", str(root), "stage", "--json"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": "下载更新失败：boom"}


def test_stage_catches_unexpected_exception_in_human_mode(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(updater, "stage_update", _Recorder(exc=OSError("disk gone")))

    rc, out, err = _run(capsys, ["--root", str(root), "stage"])

    assert rc == 1
    assert out == ""
    assert err == "下载更新失败：disk gone\n"


# ===========================================================================
# 4. status
# ===========================================================================


def test_status_json_collects_all_five_sources(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    state = {"state": "available", "current_version": OLD_VERSION, "latest_version": NEW_VERSION}
    pending = {"schema": 1, "version": NEW_VERSION, "staged_at": "2026-01-01T00:00:00Z"}
    installed = {"schema": 1, "version": OLD_VERSION, "config_hashes": {}}
    get_state = _Recorder(result=state)
    get_pending = _Recorder(result=pending)
    get_installed = _Recorder(result=installed)
    read_bootstrap_version = _Recorder(result="0.3.0")
    worker_alive = _Recorder(result=True)
    monkeypatch.setattr(updater, "get_state", get_state)
    monkeypatch.setattr(updater, "get_pending", get_pending)
    monkeypatch.setattr(updater, "get_installed", get_installed)
    monkeypatch.setattr(updater, "read_bootstrap_version", read_bootstrap_version)
    monkeypatch.setattr(updater, "worker_alive", worker_alive)

    rc, out, err = _run(capsys, ["--root", str(root), "status", "--json"])

    assert rc == 0
    assert err == ""
    assert json.loads(out) == {
        "state": state,
        "pending": pending,
        "installed": installed,
        "bootstrap_version": "0.3.0",
        "worker_alive": True,
    }
    for recorder in (get_state, get_pending, get_installed, read_bootstrap_version, worker_alive):
        args, kwargs = recorder.call
        assert args == (root.resolve(),) and kwargs == {}


def test_status_human_shows_versions_state_and_pending(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "get_state",
        _Recorder(result={"state": "available", "current_version": OLD_VERSION, "latest_version": NEW_VERSION}),
    )
    monkeypatch.setattr(updater, "get_pending", _Recorder(result={"schema": 1, "version": NEW_VERSION}))
    monkeypatch.setattr(updater, "get_installed", _Recorder(result={"schema": 1, "version": OLD_VERSION}))
    monkeypatch.setattr(updater, "read_bootstrap_version", _Recorder(result="0.3.0"))
    monkeypatch.setattr(updater, "worker_alive", _Recorder(result=False))

    rc, out, err = _run(capsys, ["--root", str(root), "status"])

    assert rc == 0
    assert err == ""
    assert out == (
        f"当前版本 {OLD_VERSION}；最新 {NEW_VERSION}；状态 available\n"
        f"待安装：{NEW_VERSION}\n"
    )


def test_status_human_shows_dash_for_missing_latest_and_hides_pending(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "get_state",
        _Recorder(result={"state": "unknown", "current_version": OLD_VERSION, "latest_version": None}),
    )
    monkeypatch.setattr(updater, "get_pending", _Recorder(result=None))
    monkeypatch.setattr(updater, "get_installed", _Recorder(result=None))
    monkeypatch.setattr(updater, "read_bootstrap_version", _Recorder(result="0.0.0"))
    monkeypatch.setattr(updater, "worker_alive", _Recorder(result=False))

    rc, out, err = _run(capsys, ["--root", str(root), "status"])

    assert rc == 0
    assert err == ""
    assert out == f"当前版本 {OLD_VERSION}；最新 -；状态 unknown\n"
    assert "待安装" not in out


def test_status_on_fresh_root_is_read_only_and_does_not_touch_network(monkeypatch, capsys, tmp_path):
    # Real read-only implementations, no ``.update`` or DB: status must not create them.
    root = tmp_path / "root"
    root.mkdir()
    (root / "VERSION").write_text(OLD_VERSION + "\n", encoding="utf-8")

    def _no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("status must not call the network or mutate update state")

    monkeypatch.setattr(updater, "perform_check", _no_network)
    monkeypatch.setattr(updater, "stage_update", _no_network)
    monkeypatch.setattr(updater, "apply_staged", _no_network)
    monkeypatch.setattr(updater, "rollback", _no_network)

    rc, out, err = _run(capsys, ["--root", str(root), "status", "--json"])

    assert rc == 0
    assert err == ""
    payload = json.loads(out)
    assert payload["state"]["state"] == "unknown"
    assert payload["state"]["current_version"] == OLD_VERSION
    assert payload["state"]["download"]["status"] == "idle"
    assert payload["pending"] is None
    assert payload["installed"] is None
    assert payload["bootstrap_version"] == "0.0.0"
    assert payload["worker_alive"] is False
    assert not (root / ".update").exists()
    assert not (root / "data").exists()


# ===========================================================================
# 5. apply
# ===========================================================================


def test_apply_json_success_merges_ok_flag_and_forwards_root(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    result = {
        "version": NEW_VERSION,
        "previous_version": OLD_VERSION,
        "needs_runtime": False,
        "migrated_config": [],
        "db_backup": None,
        "rollback_available": True,
    }
    apply_staged = _Recorder(result=result)
    monkeypatch.setattr(updater, "apply_staged", apply_staged)

    rc, out, err = _run(capsys, ["--root", str(root), "apply", "--json"])

    assert rc == 0
    assert err == ""
    assert json.loads(out) == {"ok": True, **result}
    args, kwargs = apply_staged.call
    assert args == (root.resolve(),)
    assert kwargs == {"force": False}


def test_apply_force_flag_is_forwarded_as_true(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    apply_staged = _Recorder(result={"version": NEW_VERSION, "previous_version": OLD_VERSION})
    monkeypatch.setattr(updater, "apply_staged", apply_staged)

    rc, out, err = _run(capsys, ["--root", str(root), "apply", "--json", "--force"])

    assert rc == 0
    assert err == ""
    assert json.loads(out)["ok"] is True
    args, kwargs = apply_staged.call
    assert args == (root.resolve(),)
    assert kwargs == {"force": True}


def test_apply_human_success_prints_version_and_restart_hint(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "apply_staged",
        _Recorder(result={"version": NEW_VERSION, "previous_version": OLD_VERSION}),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "apply"])

    assert rc == 0
    assert err == ""
    assert out == f"已安装更新 {NEW_VERSION}；请重新启动应用。\n"


def test_apply_blocked_by_worker_in_json_mode(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    message = "刷新任务正在运行，请等待本轮结束后再重启安装更新"
    monkeypatch.setattr(updater, "apply_staged", _Recorder(exc=updater.ApplyBlocked(message)))

    rc, out, err = _run(capsys, ["--root", str(root), "apply", "--json"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": message}


def test_apply_update_error_in_human_mode_writes_stderr_only(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    message = "没有待安装的更新"
    monkeypatch.setattr(updater, "apply_staged", _Recorder(exc=updater.ApplyError(message)))

    rc, out, err = _run(capsys, ["--root", str(root), "apply"])

    assert rc == 1
    assert out == ""
    assert err == f"安装更新失败：{message}\n"


# ===========================================================================
# 6. rollback
# ===========================================================================


def test_rollback_json_success_and_explicit_reason(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    result = {"ok": True, "rolled_back": True, "version": OLD_VERSION, "from_version": NEW_VERSION}
    rollback = _Recorder(result=result)
    monkeypatch.setattr(updater, "rollback", rollback)

    rc, out, err = _run(
        capsys,
        ["--root", str(root), "rollback", "--json", "--reason", "预检失败：boom"],
    )

    assert rc == 0
    assert err == ""
    assert "预检失败：boom"  # raw unicode in / out
    assert json.loads(out) == {"ok": True, **result}
    args, kwargs = rollback.call
    assert args == (root.resolve(),)
    assert kwargs == {"reason": "预检失败：boom"}


def test_rollback_default_and_empty_reason_fall_back_to_manual_rollback(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    rollback = _Recorder(result={"ok": True, "rolled_back": True, "version": OLD_VERSION})
    monkeypatch.setattr(updater, "rollback", rollback)

    rc, out, err = _run(capsys, ["--root", str(root), "rollback", "--json"])
    assert rc == 0 and err == ""
    assert json.loads(out)["ok"] is True
    assert rollback.calls[-1][1] == {"reason": "manual rollback"}

    # Explicit empty string is falsy -> the same default reason is used.
    rc, out, err = _run(capsys, ["--root", str(root), "rollback", "--json", "--reason", ""])
    assert rc == 0 and err == ""
    assert rollback.calls[-1][1] == {"reason": "manual rollback"}
    assert len(rollback.calls) == 2
    for args, _kwargs in rollback.calls:
        assert args == (root.resolve(),)


def test_rollback_human_success_prints_version_and_restart_hint(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "rollback",
        _Recorder(result={"ok": True, "rolled_back": True, "version": OLD_VERSION, "from_version": NEW_VERSION}),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "rollback"])

    assert rc == 0
    assert err == ""
    assert out == f"已回滚到 {OLD_VERSION}；请重新启动应用。\n"


def test_rollback_blocked_by_worker_in_json_mode(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    message = "刷新任务正在运行，暂不能回滚；请先等刷新结束"
    monkeypatch.setattr(updater, "rollback", _Recorder(exc=updater.ApplyBlocked(message)))

    rc, out, err = _run(capsys, ["--root", str(root), "rollback", "--json", "--reason", "x"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": message}


def test_rollback_update_error_in_human_mode_writes_stderr_only(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    message = "没有可用的回滚快照"
    monkeypatch.setattr(updater, "rollback", _Recorder(exc=updater.ApplyError(message)))

    rc, out, err = _run(capsys, ["--root", str(root), "rollback"])

    assert rc == 1
    assert out == ""
    assert err == f"回滚失败：{message}\n"


def test_rollback_rolls_up_all_update_errors_as_parseable_json(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    for exc in (
        updater.UpdateError("base error"),
        updater.ManifestError("manifest error"),
        updater.SignatureError("signature error"),
        updater.DownloadError("download error"),
        updater.PackageError("package error"),
        updater.ApplyBlocked("blocked error"),
    ):
        monkeypatch.setattr(updater, "rollback", _Recorder(exc=exc))
        rc, out, err = _run(capsys, ["--root", str(root), "rollback", "--json"])
        assert rc == 1, exc
        assert err == "", exc
        assert json.loads(out) == {"ok": False, "error": str(exc)}, exc


# ===========================================================================
# 6b. Unexpected (non-UpdateError) exceptions in apply / rollback
#
# Real-world trigger: on Windows a file still held open makes the rollback
# (or the apply-time file swap) raise PermissionError / OSError instead of an
# UpdateError.  ``stage`` already catches every Exception "never leave the UI
# without a parseable result"; apply/rollback must uphold the same --json
# contract: stdout is a single JSON object {"ok": false, "error": "..."},
# exit code 1, and no bare traceback on stderr / no exception escaping main().
# ===========================================================================


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("文件被占用：rankwatch.db-wal"),
        OSError("disk gone"),
        RuntimeError("boom"),
    ],
    ids=["permission-error", "os-error", "runtime-error"],
)
def test_apply_json_unexpected_exception_is_still_parseable(monkeypatch, capsys, tmp_path, exc):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(updater, "apply_staged", _Recorder(exc=exc))

    # Must return an int rc (not propagate the exception / print a traceback).
    rc, out, err = _run(capsys, ["--root", str(root), "apply", "--json"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": f"安装更新失败：{exc}"}


def test_apply_human_unexpected_exception_writes_stderr_only(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "apply_staged",
        _Recorder(exc=PermissionError("文件被占用：rankwatch.db-wal")),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "apply"])

    assert rc == 1
    assert out == ""
    assert err == "安装更新失败：文件被占用：rankwatch.db-wal\n"
    assert "Traceback" not in err


@pytest.mark.parametrize(
    "exc",
    [
        PermissionError("文件被占用：rankwatch.db-wal"),
        OSError("disk gone"),
        RuntimeError("boom"),
    ],
    ids=["permission-error", "os-error", "runtime-error"],
)
def test_rollback_json_unexpected_exception_is_still_parseable(monkeypatch, capsys, tmp_path, exc):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(updater, "rollback", _Recorder(exc=exc))

    rc, out, err = _run(capsys, ["--root", str(root), "rollback", "--json", "--reason", "x"])

    assert rc == 1
    assert err == ""
    assert json.loads(out) == {"ok": False, "error": f"回滚失败：{exc}"}


def test_rollback_human_unexpected_exception_writes_stderr_only(monkeypatch, capsys, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(
        updater,
        "rollback",
        _Recorder(exc=PermissionError("文件被占用：rankwatch.db-wal")),
    )

    rc, out, err = _run(capsys, ["--root", str(root), "rollback"])

    assert rc == 1
    assert out == ""
    assert err == "回滚失败：文件被占用：rankwatch.db-wal\n"
    assert "Traceback" not in err


# ===========================================================================
# 7. Real subprocess end-to-end (offline, throwaway root)
# ===========================================================================


def test_script_check_json_not_configured_end_to_end(tmp_path):
    root = _make_root(tmp_path, manifest_url="")
    decoy = tmp_path / "decoy-home"

    proc = _run_script(
        "--root",
        str(root),
        "check",
        "--json",
        root=decoy,
        cwd=tmp_path,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    payload = json.loads(proc.stdout)
    assert payload["state"] == "not_configured"
    assert payload["current_version"] == OLD_VERSION
    assert payload["latest_version"] is None
    assert payload["available"] is False
    assert payload["update_available"] is False
    assert payload["channel"] == "stable"
    assert payload["manifest_url"] is None
    assert payload["error"] is None

    # Explicit --root wins over RANKWATCH_HOME; state lands in the temp root only.
    state = json.loads((root / ".update" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "not_configured"
    assert state["current_version"] == OLD_VERSION
    assert state["last_check_ok"] is False
    assert state["update_available"] is False
    assert state["last_checked_at"]
    installed = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
    assert installed["version"] == OLD_VERSION
    assert not decoy.exists()


def test_script_check_human_error_is_friendly_and_exits_zero(tmp_path):
    url = f"http://127.0.0.1:{_free_port()}/manifest.json"
    root = _make_root(tmp_path, manifest_url=url)

    proc = _run_script("--root", str(root), "check", cwd=tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert proc.stdout.startswith("检查更新失败：")
    assert "下载失败" in proc.stdout
    state = json.loads((root / ".update" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "error"
    assert state["last_check_ok"] is False
    assert state["last_error"] and "下载失败" in state["last_error"]


def test_script_stage_unreachable_source_human_stderr_and_json_stdout(tmp_path):
    url = f"http://127.0.0.1:{_free_port()}/manifest.json"
    root = _make_root(tmp_path, manifest_url=url)

    human = _run_script("--root", str(root), "stage", cwd=tmp_path)

    assert human.returncode == 1
    assert human.stdout == ""
    assert human.stderr.startswith("下载更新失败：")
    assert "下载失败" in human.stderr
    state = json.loads((root / ".update" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "error"
    assert state["last_check_ok"] is False

    machine = _run_script("--root", str(root), "stage", "--json", cwd=tmp_path)

    assert machine.returncode == 1
    assert machine.stderr == ""
    payload = json.loads(machine.stdout)
    assert payload["ok"] is False
    assert "下载失败" in payload["error"]
    assert not (root / ".update" / "pending.json").exists()


def test_script_apply_failure_human_and_json(tmp_path):
    root = _make_root(tmp_path)

    human = _run_script("--root", str(root), "apply", cwd=tmp_path)
    assert human.returncode == 1
    assert human.stdout == ""
    assert human.stderr == "安装更新失败：没有待安装的更新\n"

    machine = _run_script("--root", str(root), "apply", "--json", cwd=tmp_path)
    assert machine.returncode == 1
    assert machine.stderr == ""
    assert json.loads(machine.stdout) == {"ok": False, "error": "没有待安装的更新"}


def test_script_rollback_failure_human_and_json(tmp_path):
    root = _make_root(tmp_path)

    human = _run_script("--root", str(root), "rollback", "--reason", "x", cwd=tmp_path)
    assert human.returncode == 1
    assert human.stdout == ""
    assert human.stderr == "回滚失败：没有可用的回滚快照\n"

    machine = _run_script("--root", str(root), "rollback", "--json", cwd=tmp_path)
    assert machine.returncode == 1
    assert machine.stderr == ""
    assert json.loads(machine.stdout) == {"ok": False, "error": "没有可用的回滚快照"}


def _fresh_status_payload() -> dict[str, Any]:
    return {
        "state": {
            "schema": 1,
            "state": "unknown",
            "last_checked_at": None,
            "last_check_ok": False,
            "last_error": None,
            "current_version": OLD_VERSION,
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
        },
        "pending": None,
        "installed": None,
        "bootstrap_version": "0.0.0",
        "worker_alive": False,
    }


def test_script_status_json_script_root_env_and_module_entrypoints(tmp_path):
    root = _make_root(tmp_path)
    decoy = tmp_path / "decoy-home"

    # 1) Script entry point with explicit --root (wins over RANKWATCH_HOME).
    by_root = _run_script("--root", str(root), "status", "--json", root=decoy, cwd=tmp_path)
    assert by_root.returncode == 0, by_root.stderr
    assert by_root.stderr == ""
    assert json.loads(by_root.stdout) == _fresh_status_payload()
    assert not decoy.exists()

    # 2) Script entry point with only RANKWATCH_HOME (no --root, unrelated cwd).
    by_env = _run_script("status", "--json", root=root, cwd=tmp_path)
    assert by_env.returncode == 0, by_env.stderr
    assert by_env.stderr == ""
    assert json.loads(by_env.stdout) == _fresh_status_payload()
    assert not (root / ".update").exists()  # status is read-only

    # 3) Module entry point ("python -m bootstrap.updater_cli") uses the relative import.
    module = subprocess.run(
        [sys.executable, "-m", "bootstrap.updater_cli", "--root", str(root), "status", "--json"],
        cwd=str(PROJECT_ROOT),
        env=_script_env({"RANKWATCH_HOME": str(decoy)}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    assert module.returncode == 0, module.stderr
    assert module.stderr == ""
    assert json.loads(module.stdout) == _fresh_status_payload()
    assert not decoy.exists()
    assert not (root / ".update").exists()


def test_script_help_lists_subcommands_and_common_flags(tmp_path):
    top = _run_script("--help", cwd=tmp_path)
    assert top.returncode == 0, top.stderr
    assert "usage" in top.stdout.lower()
    for command in ("check", "stage", "status", "apply", "rollback"):
        assert command in top.stdout, f"{command} missing from --help"

    check_help = _run_script("check", "--help", cwd=tmp_path)
    assert check_help.returncode == 0, check_help.stderr
    for flag in ("--json", "--manifest-url", "--keys-dir", "--timeout"):
        assert flag in check_help.stdout, f"{flag} missing from check --help"
    assert not any((tmp_path / name).exists() for name in (".update", "config", "data"))
