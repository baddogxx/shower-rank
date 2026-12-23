#!/usr/bin/env python3
"""Small stdlib CLI around bootstrap.updater (used by the app and by operators)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:  # executed as a module
    from . import updater
except ImportError:  # executed as ``python bootstrap/updater_cli.py``
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import updater  # type: ignore[no-redef]


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _root(args: argparse.Namespace) -> Path:
    return Path(args.root).expanduser().resolve() if args.root else updater.get_root()


def _cmd_check(args: argparse.Namespace) -> int:
    check = updater.perform_check(
        _root(args),
        manifest_url=args.manifest_url,
        keys_dir=Path(args.keys_dir) if args.keys_dir else None,
        timeout=args.timeout,
    )
    if args.json:
        _print_json(check.to_dict())
    else:
        if check.state == "available":
            print(f"发现新版本 {check.latest_version}（当前 {check.current_version}）")
            if check.notes:
                print(check.notes)
        elif check.state == "requires_full_package":
            print(
                f"发现新版本 {check.latest_version}，但需要下载完整安装包"
                "（运行时或启动器不兼容）。"
            )
        elif check.state == "up_to_date":
            print(f"已是最新版本（{check.current_version}）")
        elif check.state == "not_configured":
            print("尚未配置更新源，请填写 config/update.json 的 manifest_url。")
        else:
            print(f"检查更新失败：{check.error}")
    return 0


def _cmd_stage(args: argparse.Namespace) -> int:
    root = _root(args)
    try:
        result = updater.stage_update(
            root,
            manifest_url=args.manifest_url,
            keys_dir=Path(args.keys_dir) if args.keys_dir else None,
            timeout=args.timeout,
        )
        payload = {"ok": True, **result}
        if args.json:
            _print_json(payload)
        else:
            print(f"已下载并校验更新 {result.get('version')}，等待重启安装。")
        return 0
    except updater.UpdateError as exc:
        payload = {"ok": False, "error": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"下载更新失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # never leave the UI without a parseable result
        payload = {"ok": False, "error": f"下载更新失败：{exc}"}
        if args.json:
            _print_json(payload)
        else:
            print(payload["error"], file=sys.stderr)
        return 1


def _cmd_status(args: argparse.Namespace) -> int:
    root = _root(args)
    payload = {
        "state": updater.get_state(root),
        "pending": updater.get_pending(root),
        "installed": updater.get_installed(root),
        "bootstrap_version": updater.read_bootstrap_version(root),
        "worker_alive": updater.worker_alive(root),
    }
    if args.json:
        _print_json(payload)
    else:
        state = payload["state"]
        print(
            f"当前版本 {state.get('current_version')}；最新 "
            f"{state.get('latest_version') or '-'}；状态 {state.get('state')}"
        )
        if payload["pending"]:
            print(f"待安装：{payload['pending'].get('version')}")
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    root = _root(args)
    try:
        result = updater.apply_staged(root, force=bool(args.force))
        if args.json:
            _print_json({"ok": True, **result})
        else:
            print(f"已安装更新 {result.get('version')}；请重新启动应用。")
        return 0
    except updater.UpdateError as exc:
        payload = {"ok": False, "error": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"安装更新失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # keep --json parseable even for unexpected OS errors
        payload = {"ok": False, "error": f"安装更新失败：{exc}"}
        if args.json:
            _print_json(payload)
        else:
            print(payload["error"], file=sys.stderr)
        return 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    root = _root(args)
    try:
        result = updater.rollback(root, reason=args.reason or "manual rollback")
        if args.json:
            _print_json({"ok": True, **result})
        else:
            print(f"已回滚到 {result.get('version')}；请重新启动应用。")
        return 0
    except updater.UpdateError as exc:
        payload = {"ok": False, "error": str(exc)}
        if args.json:
            _print_json(payload)
        else:
            print(f"回滚失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # keep --json parseable even for unexpected OS errors
        payload = {"ok": False, "error": f"回滚失败：{exc}"}
        if args.json:
            _print_json(payload)
        else:
            print(payload["error"], file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="updater_cli",
        description="Shower Rank 更新器命令行（bootstrap 层，独立于业务代码）",
    )
    parser.add_argument("--root", help="安装根目录（默认自动定位或 RANKWATCH_HOME）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
        p.add_argument("--manifest-url", help="覆盖 config/update.json 的更新源地址")
        p.add_argument("--keys-dir", help="公钥目录（默认 bootstrap/keys）")
        p.add_argument("--timeout", type=float, default=updater.DEFAULT_TIMEOUT)

    p_check = sub.add_parser("check", help="检查更新并写入 .update/state.json")
    add_common(p_check)
    p_check.set_defaults(func=_cmd_check)

    p_stage = sub.add_parser("stage", help="下载、验签并暂存更新（不替换运行文件）")
    add_common(p_stage)
    p_stage.set_defaults(func=_cmd_stage)

    p_status = sub.add_parser("status", help="查看更新状态、待安装项与已安装信息")
    p_status.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_status.set_defaults(func=_cmd_status)

    p_apply = sub.add_parser("apply", help="安装已暂存更新（请先停掉应用）")
    p_apply.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_apply.add_argument("--force", action="store_true", help="跳过 worker 存活检查（危险）")
    p_apply.set_defaults(func=_cmd_apply)

    p_rollback = sub.add_parser("rollback", help="回滚到上一个版本（请先停掉应用）")
    p_rollback.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_rollback.add_argument("--reason", help="回滚原因（写入 last_apply.error）")
    p_rollback.set_defaults(func=_cmd_rollback)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
