#!/usr/bin/env python3
"""shower-rank 在线更新冒烟演练（自包含，离线可用）。

做两件事
--------
1. **构建产物校验**：检查 `release/` 里的 `manifest.json`、`manifest.json.sig`、
   `SHA256SUMS.txt`、`app-*.zip`、`runtime-*.zip`、full/lite 安装包：
   Ed25519 验签、大小/SHA256、zip CRC、顶层结构、必需文件、`.update/installed.json`
   与 config_hashes、full 与 lite 一致性、私钥/缓存/数据目录未混入等。
2. **本地端到端演练**：用 `scripts/update_server.py` 在 127.0.0.1 临时端口起只读
   HTTP 源，并把 full/lite 包解压到临时目录模拟旧版本（0.2.0），调用真实的
   `bootstrap/updater_cli.py` 完成 check → stage → apply → rollback：
     * full 旧安装：app-only 更新（runtime id 相同 → 不下载 runtime）、
       用户改过的 config 迁移到 `data/config/`、回滚恢复旧 config；
     * full 旧安装：把旧 `.runtime/runtime.json` 的 id 改掉 → 触发 runtime 整目录替换，
       更新后直接用新的 `.runtime/python/python.exe` 验证可 import cryptography，再回滚；
     * lite 旧安装：无 `.runtime`，不下载 runtime，应用更新后仍不产生 `.runtime`；
     * 篡改 manifest 一个字节 → updater 验签失败（state=error）。

默认不修改 `release/` 与源码树，只在系统临时目录工作（`--keep-temp` 可保留现场）。
需要当前 Python 装有 cryptography（.venv 已安装）。

用法（在 shower-rank 根目录）::

    .venv\\Scripts\\python.exe scripts\\update_smoke.py --release-dir ..\\release
    .venv\\Scripts\\python.exe scripts\\update_smoke.py --release-dir ..\\release --json
    .venv\\Scripts\\python.exe scripts\\update_smoke.py --release-dir ..\\release --skip-updater
    # 只校验验收源（无 full/lite 包时）：
    .venv\\Scripts\\python.exe scripts\\update_smoke.py --release-dir ..\\release\\acceptance-0.3.1 --allow-missing-packages --skip-updater

退出码：0 全部通过；1 有失败项；2 参数/前置条件错误。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RELEASE_DIR = PROJECT_ROOT.parent / "release"
UPDATER_CLI = PROJECT_ROOT / "bootstrap" / "updater_cli.py"
SERVER_SCRIPT = PROJECT_ROOT / "scripts" / "update_server.py"
PUBLIC_KEY_DIR = PROJECT_ROOT / "bootstrap" / "keys"
PRIVATE_KEY_DIR = PROJECT_ROOT.parent / "release-keys"
SERVICE_NAME = "shower-rank-update-server"

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")

APP_TOP_ALLOWED = {"VERSION", "src", "config", "docs", "README.md", "使用说明.txt"}
APP_REQUIRED = {
    "VERSION",
    "README.md",
    "使用说明.txt",
    "src/rankwatch/app.py",
    "config/settings.yaml",
    "config/boards.yaml",
    "config/taxonomy.yaml",
    "config/update.json",
    "docs/UPDATE.md",
}
APP_FORBIDDEN_TOP = {
    "bootstrap",
    "tests",
    "scripts",
    "data",
    ".update",
    ".runtime",
    "release",
    ".venv",
    ".git",
    "release-keys",
}

PACKAGE_TOP_ALLOWED = {
    "bootstrap",
    "config",
    "docs",
    "src",
    ".runtime",
    ".update",
    "VERSION",
    "README.md",
    "使用说明.txt",
    "start.bat",
    "启动.bat",
    "pyproject.toml",
    "requirements.txt",
    ".gitignore",
    ".gitattributes",
}
PACKAGE_TOP_FORBIDDEN = {"data", "release", ".venv", ".git", "tests", "scripts", "release-keys"}
PACKAGE_REQUIRED = {
    "VERSION",
    "README.md",
    "使用说明.txt",
    "start.bat",
    "启动.bat",
    "pyproject.toml",
    "requirements.txt",
    ".gitignore",
    ".gitattributes",
    "bootstrap/VERSION",
    "bootstrap/updater.py",
    "bootstrap/updater_cli.py",
    "bootstrap/launcher.py",
    "bootstrap/keys/release-1.pem",
    "config/update.json",
    "config/settings.yaml",
    "config/boards.yaml",
    "config/taxonomy.yaml",
    "docs/UPDATE.md",
    "src/rankwatch/app.py",
    ".update/installed.json",
}
FULL_REQUIRED_EXTRA = {
    ".runtime/runtime.json",
    ".runtime/python/python.exe",
    ".runtime/python/Lib/site-packages/cryptography/__init__.py",
}
FORBIDDEN_ANYWHERE_PARTS = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".git",
    ".venv",
    "release-keys",
}
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".key", ".p12", ".pfx", ".jks")
GARBAGE_NAMES = {"Thumbs.db", ".DS_Store", "desktop.ini"}

UPDATER_TIMEOUT = 300  # 单次 stage/apply 子进程上限（含 109MB runtime 下载与解压）


# ---------------------------------------------------------------------------
# 报告器
# ---------------------------------------------------------------------------
class SmokeError(RuntimeError):
    """前置条件/流程失败，无法继续。"""


class Reporter:
    def __init__(self, *, json_mode: bool = False) -> None:
        self.json_mode = json_mode
        self.records: list[dict[str, str]] = []
        self.section_name = ""

    def section(self, name: str) -> None:
        self.section_name = name
        if not self.json_mode:
            print(f"\n== {name} ==")

    def _record(self, status: str, name: str, detail: str) -> None:
        self.records.append({"section": self.section_name, "status": status, "check": name, "detail": detail})
        if self.json_mode:
            return
        prefix = {"pass": "[PASS]", "fail": "[FAIL]", "warn": "[WARN]", "skip": "[SKIP]"}[status]
        line = f"  {prefix} {name}"
        if detail:
            line += f" — {detail}"
        print(line, flush=True)

    def ok(self, name: str, detail: str = "") -> None:
        self._record("pass", name, detail)

    def fail(self, name: str, detail: str = "") -> None:
        self._record("fail", name, detail)

    def warn(self, name: str, detail: str = "") -> None:
        self._record("warn", name, detail)

    def skip(self, name: str, detail: str = "") -> None:
        self._record("skip", name, detail)

    def check(self, cond: Any, name: str, *, ok_detail: str = "", fail_detail: str = "") -> bool:
        if cond:
            self.ok(name, ok_detail)
            return True
        self.fail(name, fail_detail)
        return False

    def counts(self) -> dict[str, int]:
        out = {"pass": 0, "fail": 0, "warn": 0, "skip": 0}
        for rec in self.records:
            out[rec["status"]] += 1
        return out


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _sha256_file(path: Path, cache: dict[str, str] | None = None) -> str:
    key = str(path.resolve())
    if cache is not None and key in cache:
        return cache[key]
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    value = digest.hexdigest()
    if cache is not None:
        cache[key] = value
    return value


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value: Any) -> bool:
    return isinstance(value, str)


def _zip_bytes(zip_path: Path, name: str) -> bytes:
    with zipfile.ZipFile(zip_path) as zf:
        return zf.read(name)


def _parse_utc_z(value: str) -> bool:
    if not UTC_Z_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _forbidden_member(rel: str) -> str | None:
    """检查 zip 内相对路径是否存在缓存/私钥/垃圾文件；返回原因或 None。"""
    parts = rel.split("/")
    if rel.startswith("/") or "\\" in rel or ":" in rel:
        return "绝对路径/反斜杠/盘符"
    if any(p in ("", ".", "..") for p in parts):
        return "空路径段或 .. 穿越"
    for part in parts:
        if part in FORBIDDEN_ANYWHERE_PARTS:
            return f"禁止目录 {part}"
    if parts[-1] in GARBAGE_NAMES:
        return f"系统垃圾文件 {parts[-1]}"
    lower = parts[-1].lower()
    if lower.endswith(FORBIDDEN_SUFFIXES):
        return f"缓存/私钥文件 {parts[-1]}"
    return None


def _long_path(path: Path | str) -> str:
    r"""Windows 扩展长度路径（``\\?\`` 前缀）。

    完整更新解压出的 runtime 会带有接近/超过 MAX_PATH 的深层文件（例如
    ``.runtime\python\Lib\site-packages\...``），它们会留在演练临时安装根的
    ``.update\staging`` / ``.update\rollback\failed_new`` 中；普通 ``shutil.rmtree``
    无法删除这些文件，必须用扩展长度路径清理。
    """

    text = os.path.abspath(str(path))
    if os.name != "nt":
        return text
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text.lstrip("\\")
    return "\\\\?\\" + text


def _rmtree(path: Path) -> None:
    """尽力清理临时目录（含只读文件与超过 MAX_PATH 的深层 runtime 文件）。"""

    target = _long_path(path)
    if not os.path.lexists(target):
        return

    def _onexc(func: Any, item: str, _exc: Any) -> None:
        try:
            os.chmod(item, 0o700)
            func(item)
        except Exception:  # noqa: BLE001
            pass

    for _ in range(4):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(target, onexc=_onexc)
            else:  # pragma: no cover - 兼容 3.11
                shutil.rmtree(target, onerror=lambda f, p, e: _onexc(f, p, e))
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.4)
    shutil.rmtree(target, ignore_errors=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# 第 1 部分：构建产物静态校验
# ---------------------------------------------------------------------------
def verify_release(release_dir: Path, expected_version: str | None, rep: Reporter) -> dict[str, Any]:
    update_dir = release_dir / "update" / "stable"
    manifest_path = update_dir / "manifest.json"
    sig_path = update_dir / "manifest.json.sig"
    cache: dict[str, str] = {}

    rep.section("1. 清单、Ed25519 签名与 SHA256")
    if not manifest_path.is_file():
        raise SmokeError(
            f"未找到 {manifest_path}；请先运行: .venv\\Scripts\\python.exe scripts\\build_release.py build"
        )
    manifest_raw = manifest_path.read_bytes()
    sig_text = sig_path.read_text(encoding="ascii") if sig_path.is_file() else ""
    rep.check(
        sig_path.is_file(),
        "存在 manifest.json.sig",
        fail_detail=f"缺少 {sig_path}",
    )
    sig_lines = [line for line in sig_text.splitlines() if line.strip()]
    rep.check(
        len(sig_lines) == 1 and len(sig_text.splitlines()) == 1,
        "manifest.json.sig 为单行 base64（无多余行）",
        fail_detail=f"行数={len(sig_text.splitlines())}",
    )
    sig_bytes = b""
    try:
        sig_bytes = base64.b64decode(sig_text.strip(), validate=True)
        b64_ok = True
    except (binascii.Error, ValueError) as exc:
        b64_ok = False
        rep.fail("manifest.json.sig 是合法 base64", str(exc))
    if b64_ok:
        rep.ok("manifest.json.sig 是合法 base64")
    rep.check(len(sig_bytes) == 64, "Ed25519 签名长度为 64 字节", fail_detail=f"实际 {len(sig_bytes)} 字节")

    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError(f"manifest.json 不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SmokeError("manifest.json 顶层不是 JSON 对象")

    # -- 契约字段 ---------------------------------------------------------
    rep.check(manifest.get("schema") == 1, "manifest.schema == 1", fail_detail=f"实际 {manifest.get('schema')!r}")
    rep.check(
        manifest.get("product") == "shower-rank",
        "manifest.product == \"shower-rank\"",
        fail_detail=f"实际 {manifest.get('product')!r}",
    )
    rep.check(manifest.get("channel") == "stable", "manifest.channel == \"stable\"", fail_detail=f"实际 {manifest.get('channel')!r}")
    version = manifest.get("version")
    version_ok = _is_str(version) and bool(SEMVER_RE.match(version))
    rep.check(version_ok, "manifest.version 为 x.y.z 语义化版本", fail_detail=f"实际 {version!r}")
    version = str(version or "")
    if expected_version is not None:
        rep.check(
            version == expected_version,
            f"manifest.version 与预期版本 {expected_version} 一致",
            fail_detail=f"manifest={version!r}, expected={expected_version!r}",
        )
    published_at = manifest.get("published_at")
    rep.check(
        _is_str(published_at) and _parse_utc_z(published_at),
        "manifest.published_at 为 UTC ISO Z 时间",
        ok_detail=str(published_at),
        fail_detail=f"实际 {published_at!r}",
    )
    rep.check(_is_str(manifest.get("notes")), "manifest.notes 为字符串", fail_detail=f"实际 {type(manifest.get('notes')).__name__}")
    key_id = manifest.get("key_id")
    rep.check(key_id == "release-1", "manifest.key_id == \"release-1\"", fail_detail=f"实际 {key_id!r}")
    min_bootstrap = manifest.get("min_bootstrap")
    rep.check(
        _is_str(min_bootstrap) and bool(SEMVER_RE.match(min_bootstrap)),
        "manifest.min_bootstrap 为语义化版本",
        ok_detail=str(min_bootstrap),
        fail_detail=f"实际 {min_bootstrap!r}",
    )
    rep.check(manifest.get("db_schema") == 1, "manifest.db_schema == 1", fail_detail=f"实际 {manifest.get('db_schema')!r}")

    app = manifest.get("app") if isinstance(manifest.get("app"), dict) else {}
    runtime = manifest.get("runtime") if isinstance(manifest.get("runtime"), dict) else {}
    runtime_id = runtime.get("id") if _is_str(runtime.get("id")) else ""
    app_expected_name = f"app-{version}.zip"
    runtime_expected_name = f"runtime-{runtime_id}.zip"
    rep.check(
        app.get("file") == app_expected_name,
        f"manifest.app.file == {app_expected_name}",
        fail_detail=f"实际 {app.get('file')!r}",
    )
    rep.check(
        runtime.get("file") == runtime_expected_name,
        f"manifest.runtime.file == {runtime_expected_name}",
        fail_detail=f"实际 {runtime.get('file')!r}",
    )
    rep.check(
        _is_str(app.get("sha256")) and bool(SHA256_RE.match(app.get("sha256", ""))),
        "manifest.app.sha256 为 64 位小写 hex",
        fail_detail=f"实际 {app.get('sha256')!r}",
    )
    rep.check(
        _is_str(runtime.get("sha256")) and bool(SHA256_RE.match(runtime.get("sha256", ""))),
        "manifest.runtime.sha256 为 64 位小写 hex",
        fail_detail=f"实际 {runtime.get('sha256')!r}",
    )
    rep.check(_is_int(app.get("size")) and app.get("size", 0) > 0, "manifest.app.size 为正整数", fail_detail=f"实际 {app.get('size')!r}")
    rep.check(
        _is_int(runtime.get("size")) and runtime.get("size", 0) > 0,
        "manifest.runtime.size 为正整数",
        fail_detail=f"实际 {runtime.get('size')!r}",
    )
    rep.check(bool(runtime_id), "manifest.runtime.id 非空", ok_detail=runtime_id, fail_detail=f"实际 {runtime.get('id')!r}")

    # -- 公钥与验签 -------------------------------------------------------
    key_path = PUBLIC_KEY_DIR / f"{key_id}.pem"
    rep.check(key_path.is_file(), f"公钥 {key_path.name} 存在", fail_detail=f"缺少 {key_path}")
    public_key = None
    if key_path.is_file():
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            loaded = serialization.load_pem_public_key(key_path.read_bytes())
            rep.check(isinstance(loaded, Ed25519PublicKey), "公钥类型为 Ed25519", fail_detail=f"实际 {type(loaded).__name__}")
            public_key = loaded if isinstance(loaded, Ed25519PublicKey) else None
        except Exception as exc:  # noqa: BLE001
            rep.fail("加载 Ed25519 公钥", f"{type(exc).__name__}: {exc}")
        if public_key is not None:
            verified = False
            error = ""
            try:
                public_key.verify(sig_bytes, manifest_raw)
                verified = True
            except InvalidSignature:
                error = "InvalidSignature（manifest 字节或签名被改动，或公私钥不配对）"
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            rep.check(
                verified,
                "manifest.json 原始字节 Ed25519 验签通过（bootstrap/keys/release-1.pem）",
                fail_detail=error,
            )

    # -- SHA256SUMS.txt ---------------------------------------------------
    sums_path = release_dir / "SHA256SUMS.txt"
    app_name = str(app.get("file") or app_expected_name)
    runtime_name = str(runtime.get("file") or runtime_expected_name)
    update_rel = "update/stable/"
    full_name = f"shower-rank-v{version}.zip"
    lite_name = f"shower-rank-v{version}-lite.zip"
    full_path = release_dir / full_name
    lite_path = release_dir / lite_name
    rep.check(sums_path.is_file(), "release/SHA256SUMS.txt 存在", fail_detail=f"缺少 {sums_path}")
    if sums_path.is_file():
        listed: dict[str, str] = {}
        parse_errors: list[str] = []
        for line_no, raw_line in enumerate(sums_path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw_line.strip()
            if not line:
                continue
            m = SUMS_LINE_RE.match(line)
            if not m:
                parse_errors.append(f"第 {line_no} 行格式不合法: {line[:80]}")
                continue
            digest, rel = m.group(1).lower(), m.group(2).strip()
            if rel.startswith("/") or ".." in rel.split("/") or "\\" in rel or ":" in rel:
                parse_errors.append(f"第 {line_no} 行路径不安全: {rel}")
                continue
            listed[rel] = digest
        rep.check(not parse_errors, "SHA256SUMS.txt 每行均为 <64hex>  <相对路径>", fail_detail="; ".join(parse_errors[:5]))
        required_sums = {
            update_rel + app_name,
            update_rel + runtime_name,
            update_rel + "manifest.json",
            update_rel + "manifest.json.sig",
        }
        for extra in (full_name, lite_name):
            if (release_dir / extra).is_file():
                required_sums.add(extra)
        missing_sums = sorted(required_sums - set(listed))
        rep.check(not missing_sums, "SHA256SUMS.txt 覆盖本次全部产物", fail_detail=f"缺少条目: {missing_sums}")
        mismatched: list[str] = []
        absent: list[str] = []
        for rel, digest in sorted(listed.items()):
            path = release_dir / Path(*rel.split("/"))
            if not path.is_file():
                absent.append(rel)
                continue
            if _sha256_file(path, cache) != digest:
                mismatched.append(rel)
        rep.check(not absent, "SHA256SUMS.txt 列出的文件全部存在", fail_detail=f"不存在: {absent}")
        rep.check(not mismatched, "SHA256SUMS.txt 所有哈希与实际文件一致", fail_detail=f"不一致: {mismatched}")

    # -- app / runtime 更新包 --------------------------------------------
    rep.section("2. app zip 与 runtime zip")
    app_path = update_dir / app_name
    runtime_path = update_dir / runtime_name
    app_ok = False
    runtime_ok = False
    if not app_path.is_file():
        rep.fail("app 更新包存在", f"缺少 {app_path}")
    else:
        size = app_path.stat().st_size
        rep.check(size == app.get("size"), "app zip 大小与 manifest.app.size 一致", ok_detail=f"{size} B", fail_detail=f"实际 {size}, manifest {app.get('size')}")
        digest = _sha256_file(app_path, cache)
        rep.check(digest == app.get("sha256"), "app zip SHA256 与 manifest.app.sha256 一致", ok_detail=digest, fail_detail=f"实际 {digest}, manifest {app.get('sha256')}")
        try:
            app_ok = _verify_app_zip(app_path, version, rep)
        except Exception as exc:  # noqa: BLE001
            rep.fail("app zip 结构校验未抛出异常", f"{type(exc).__name__}: {exc}")

    if not runtime_path.is_file():
        rep.fail("runtime 更新包存在", f"缺少 {runtime_path}")
    else:
        size = runtime_path.stat().st_size
        rep.check(size == runtime.get("size"), "runtime zip 大小与 manifest.runtime.size 一致", ok_detail=f"{size} B", fail_detail=f"实际 {size}, manifest {runtime.get('size')}")
        digest = _sha256_file(runtime_path, cache)
        rep.check(digest == runtime.get("sha256"), "runtime zip SHA256 与 manifest.runtime.sha256 一致", ok_detail=digest, fail_detail=f"实际 {digest}, manifest {runtime.get('sha256')}")
        try:
            runtime_ok = _verify_runtime_zip(runtime_path, runtime_id, rep)
        except Exception as exc:  # noqa: BLE001
            rep.fail("runtime zip 结构校验未抛出异常", f"{type(exc).__name__}: {exc}")

    # -- full / lite ------------------------------------------------------
    rep.section("3. full / lite 安装包")
    full_info: dict[str, Any] | None = None
    lite_info: dict[str, Any] | None = None
    if not full_path.is_file():
        rep.fail("full 安装包存在", f"缺少 {full_path}")
    else:
        try:
            full_info = _verify_package(full_path, lite=False, manifest=manifest, version=version, rep=rep)
        except Exception as exc:  # noqa: BLE001
            rep.fail("full 安装包校验未抛出异常", f"{type(exc).__name__}: {exc}")
    if not lite_path.is_file():
        rep.fail("lite 安装包存在", f"缺少 {lite_path}")
    else:
        try:
            lite_info = _verify_package(lite_path, lite=True, manifest=manifest, version=version, rep=rep)
        except Exception as exc:  # noqa: BLE001
            rep.fail("lite 安装包校验未抛出异常", f"{type(exc).__name__}: {exc}")

    if full_info is not None and lite_info is not None:
        rep.section("3b. full 与 lite 一致性")
        full_no_rt = {rel for rel in full_info["rels"] if not rel.startswith(".runtime/")}
        lite_rels = set(lite_info["rels"])
        rep.check(
            full_no_rt == lite_rels,
            "full 去掉 .runtime/ 后与 lite 的条目集合完全一致",
            fail_detail=f"仅 full 有: {sorted(full_no_rt - lite_rels)[:10]}; 仅 lite 有: {sorted(lite_rels - full_no_rt)[:10]}",
        )
        diffs: list[str] = []
        for rel in sorted(full_no_rt & lite_rels):
            if rel == ".update/installed.json":
                continue
            if full_info["crc"].get(rel) != lite_info["crc"].get(rel):
                diffs.append(rel)
        rep.check(not diffs, "full 与 lite 的非 installed.json 条目内容一致（CRC 相同）", fail_detail=f"不一致: {diffs[:10]}")
        inst_full = full_info["installed"]
        inst_lite = lite_info["installed"]
        keys_to_compare = ("schema", "version", "bootstrap_version", "db_schema", "config_hashes")
        diff_keys = [k for k in keys_to_compare if inst_full.get(k) != inst_lite.get(k)]
        rep.check(not diff_keys, "full 与 lite 的 installed.json 除 runtime_id/installed_at 外一致", fail_detail=f"不一致字段: {diff_keys}")
        rep.check(
            inst_full.get("runtime_id") == runtime_id and inst_lite.get("runtime_id") is None,
            "installed.runtime_id: full=manifest.runtime.id, lite=null",
            ok_detail=f"full={inst_full.get('runtime_id')}, lite={inst_lite.get('runtime_id')}",
            fail_detail=f"full={inst_full.get('runtime_id')!r}, lite={inst_lite.get('runtime_id')!r}, manifest={runtime_id!r}",
        )
    elif full_info is not None:
        rep.check(full_info["installed"].get("runtime_id") == runtime_id, "full installed.runtime_id == manifest.runtime.id")
    elif lite_info is not None:
        rep.check(lite_info["installed"].get("runtime_id") is None, "lite installed.runtime_id == null")

    # -- 密钥/敏感目录卫生 -------------------------------------------------
    rep.section("3c. 密钥与敏感目录卫生")
    key_files_in_release = [
        str(p.relative_to(release_dir)) for p in release_dir.rglob("*") if p.is_file() and p.name.lower().endswith((".key", ".p12", ".pfx", ".jks"))
    ]
    rep.check(not key_files_in_release, "release/ 内没有 *.key/*.p12/*.pfx 文件", fail_detail=f"发现: {key_files_in_release}")
    rep.check(
        "release-keys" not in {part.lower() for part in release_dir.parts},
        "release/ 路径不位于 release-keys 目录下",
    )
    stray_keys_in_repo = [str(p) for p in PROJECT_ROOT.rglob("*.key") if ".runtime" not in p.parts and ".venv" not in p.parts]
    rep.check(not stray_keys_in_repo, "项目源码树内没有 *.key 私钥文件", fail_detail=f"发现: {stray_keys_in_repo[:5]}")
    rep.check((PROJECT_ROOT / "release-keys").exists() is False, "项目根目录下不存在 release-keys/ 目录")
    rep.check(
        not (PUBLIC_KEY_DIR.is_dir() and any(p.suffix.lower() == ".key" for p in PUBLIC_KEY_DIR.iterdir())),
        "bootstrap/keys/ 下没有私钥文件",
    )
    rep.check(
        PRIVATE_KEY_DIR.resolve() not in PROJECT_ROOT.resolve().parents and PRIVATE_KEY_DIR.resolve() != PROJECT_ROOT.resolve(),
        "默认私钥目录 release-keys/ 位于项目根目录之外",
    )

    return {
        "release_dir": release_dir,
        "update_dir": update_dir,
        "manifest": manifest,
        "manifest_raw": manifest_raw,
        "version": version,
        "runtime_id": runtime_id,
        "app_path": app_path,
        "runtime_path": runtime_path,
        "app_ok": app_ok,
        "runtime_ok": runtime_ok,
        "full_path": full_path if full_path.is_file() else None,
        "lite_path": lite_path if lite_path.is_file() else None,
        "full_info": full_info,
        "lite_info": lite_info,
    }


def _verify_app_zip(app_path: Path, version: str, rep: Reporter) -> bool:
    with zipfile.ZipFile(app_path) as zf:
        bad = zf.testzip()
        rep.check(bad is None, "app zip CRC 完整（testzip）", fail_detail=f"损坏条目: {bad}")
        infos = zf.infolist()
        names = [info.filename for info in infos]
        rep.check(len(names) == len(set(names)), "app zip 无重复条目", fail_detail=f"条目数 {len(names)}, 去重后 {len(set(names))}")
        tops = {name.split("/")[0] for name in names}
        rep.check(
            tops <= APP_TOP_ALLOWED,
            "app zip 顶层仅允许 VERSION/src/config/docs/README.md/使用说明.txt（无 bootstrap、无 shower-rank/ 前缀）",
            fail_detail=f"多余顶层: {sorted(tops - APP_TOP_ALLOWED)}",
        )
        missing = sorted(APP_REQUIRED - set(names))
        rep.check(not missing, "app zip 包含 updater 所需的全部 APP_REQUIRED 文件", fail_detail=f"缺少: {missing}")
        docs = [name for name in names if name.startswith("docs/") and not name.endswith("/")]
        rep.check(len(docs) >= 2, "app zip 的 docs/ 非空且包含 docs/UPDATE.md", ok_detail=f"{len(docs)} 个文档", fail_detail=f"docs 条目: {docs}")
        bad_members = []
        for name in names:
            reason = _forbidden_member(name)
            if reason:
                bad_members.append(f"{name}（{reason}）")
            elif name.split("/")[0] in APP_FORBIDDEN_TOP:
                bad_members.append(f"{name}（禁止顶层 {name.split('/')[0]}）")
        rep.check(not bad_members, "app zip 不含 __pycache__/.pyc/.update/data/.runtime/tests/scripts 等", fail_detail=f"{bad_members[:8]}")
        updater_required = ("src/rankwatch/app.py", "config/settings.yaml", "config/boards.yaml", "config/taxonomy.yaml", "config/update.json")
        empty = [name for name in updater_required if name in names and zf.getinfo(name).file_size == 0]
        rep.check(not empty, "app zip 关键文件均非空", fail_detail=f"空文件: {empty}")
        if "VERSION" in names:
            zip_version = zf.read("VERSION").decode("utf-8", errors="replace").strip()
            rep.check(zip_version == version, "app zip 内 VERSION 与 manifest.version 一致", ok_detail=zip_version, fail_detail=f"zip={zip_version!r}, manifest={version!r}")
        else:
            rep.fail("app zip 内 VERSION 与 manifest.version 一致", "缺少 VERSION")
        if "config/update.json" in names:
            try:
                json.loads(zf.read("config/update.json").decode("utf-8"))
                rep.ok("app zip 内 config/update.json 为合法 JSON")
            except Exception as exc:  # noqa: BLE001
                rep.fail("app zip 内 config/update.json 为合法 JSON", f"{type(exc).__name__}: {exc}")
        if "docs/UPDATE.md" in names:
            doc = zf.read("docs/UPDATE.md").decode("utf-8", errors="replace")
            rep.check(len(doc) >= 2000, "app zip 内 docs/UPDATE.md 为完整指南（非占位）", ok_detail=f"{len(doc)} 字符", fail_detail=f"仅 {len(doc)} 字符")
    return True


def _verify_runtime_zip(runtime_path: Path, runtime_id: str, rep: Reporter) -> bool:
    with zipfile.ZipFile(runtime_path) as zf:
        bad = zf.testzip()
        rep.check(bad is None, "runtime zip CRC 完整（testzip）", fail_detail=f"损坏条目: {bad}")
        infos = zf.infolist()
        names = [info.filename for info in infos]
        rep.check(len(names) == len(set(names)), "runtime zip 无重复条目", fail_detail=f"条目数 {len(names)}, 去重后 {len(set(names))}")
        tops = {name.split("/")[0] for name in names}
        rep.check(tops == {".runtime"}, "runtime zip 顶层仅 .runtime/（无 shower-rank/ 前缀）", fail_detail=f"实际顶层: {sorted(tops)}")
        required = {".runtime/runtime.json", ".runtime/python/python.exe", ".runtime/python/Lib/site-packages/cryptography/__init__.py"}
        missing = sorted(required - set(names))
        rep.check(not missing, "runtime zip 含 runtime.json、python.exe 与 cryptography 包", fail_detail=f"缺少: {missing}")
        bad_members = []
        for name in names:
            reason = _forbidden_member(name)
            if reason:
                bad_members.append(f"{name}（{reason}）")
        rep.check(not bad_members, "runtime zip 不含 __pycache__/.pyc/私钥等", fail_detail=f"{bad_members[:8]}")
        if ".runtime/runtime.json" in names:
            try:
                meta = json.loads(zf.read(".runtime/runtime.json").decode("utf-8"))
                rep.check(
                    isinstance(meta, dict) and meta.get("id") == runtime_id,
                    "runtime zip 内 .runtime/runtime.json 的 id 与 manifest.runtime.id 一致",
                    ok_detail=str(meta.get("id") if isinstance(meta, dict) else None),
                    fail_detail=f"实际 {meta!r}, manifest={runtime_id!r}",
                )
                rep.check(
                    isinstance(meta, dict) and _is_str(meta.get("python")) and bool(meta.get("architecture")),
                    "runtime.json 含 python/architecture 元数据",
                    ok_detail=f"python={meta.get('python') if isinstance(meta, dict) else None}, arch={meta.get('architecture') if isinstance(meta, dict) else None}",
                )
            except Exception as exc:  # noqa: BLE001
                rep.fail("runtime zip 内 .runtime/runtime.json 可解析", f"{type(exc).__name__}: {exc}")
        if ".runtime/python/python.exe" in names:
            rep.check(zf.getinfo(".runtime/python/python.exe").file_size > 100_000, "runtime zip 内 python.exe 为真实可执行文件")
        crypto_members = [name for name in names if name.startswith(".runtime/python/Lib/site-packages/cryptography/")]
        rep.check(len(crypto_members) > 20, "runtime zip 内 cryptography 包内容完整", ok_detail=f"{len(crypto_members)} 个文件", fail_detail=f"仅 {len(crypto_members)} 个文件")
        cffi_members = [name for name in names if name.startswith(".runtime/python/Lib/site-packages/cffi/")]
        rep.check(bool(cffi_members), "runtime zip 内含 cffi 依赖", ok_detail=f"{len(cffi_members)} 个文件")
    return True


def _verify_package(
    zip_path: Path,
    *,
    lite: bool,
    manifest: dict[str, Any],
    version: str,
    rep: Reporter,
) -> dict[str, Any]:
    label = "lite" if lite else "full"
    runtime_id = str(manifest["runtime"]["id"])
    with zipfile.ZipFile(zip_path) as zf:
        bad = zf.testzip()
        rep.check(bad is None, f"[{label}] zip CRC 完整（testzip，含 .runtime 全量解压校验）", fail_detail=f"损坏条目: {bad}")
        infos = zf.infolist()
        names = [info.filename for info in infos]
        rep.check(len(names) == len(set(names)), f"[{label}] zip 无重复条目（.runtime 仅出现一次）", fail_detail=f"条目数 {len(names)}, 去重后 {len(set(names))}")
        prefix = "shower-rank/"
        not_prefixed = [name for name in names if not name.startswith(prefix) or name == "shower-rank/"]
        rep.check(not not_prefixed, f"[{label}] 所有条目位于 shower-rank/ 顶层下", fail_detail=f"异常条目: {not_prefixed[:6]}")
        rel_to_info = {name[len(prefix):]: info for name, info in zip(names, infos) if name.startswith(prefix)}
        rels = set(rel_to_info)

        required = set(PACKAGE_REQUIRED) | (set() if lite else set(FULL_REQUIRED_EXTRA))
        missing = sorted(required - rels)
        rep.check(not missing, f"[{label}] 包含全部必需文件（bootstrap/VERSION、launcher、公钥、docs/UPDATE.md、installed.json 等）", fail_detail=f"缺少: {missing}")

        bad_members: list[str] = []
        for rel in sorted(rels):
            reason = _forbidden_member(rel)
            if reason:
                bad_members.append(f"{rel}（{reason}）")
                continue
            top = rel.split("/", 1)[0]
            if top in PACKAGE_TOP_FORBIDDEN:
                bad_members.append(f"{rel}（禁止顶层 {top}）")
            elif top not in PACKAGE_TOP_ALLOWED:
                bad_members.append(f"{rel}（未知顶层 {top}）")
            elif top == ".update" and rel != ".update/installed.json":
                bad_members.append(f"{rel}（.update 只允许 installed.json）")
        rep.check(
            not bad_members,
            f"[{label}] 不含 data/.update 其他文件/tests/scripts/release-keys/.venv/.git/__pycache__/私钥",
            fail_detail=f"{bad_members[:8]}",
        )
        runtime_entries = sorted(rel for rel in rels if rel.startswith(".runtime/"))
        if lite:
            rep.check(not runtime_entries, f"[{label}] 不含任何 .runtime/ 条目", fail_detail=f"发现 {len(runtime_entries)} 个: {runtime_entries[:5]}")
        else:
            rep.check(bool(runtime_entries), f"[{label}] 含 .runtime/ 条目", ok_detail=f"{len(runtime_entries)} 个")
            for need in (".runtime/runtime.json", ".runtime/python/python.exe", ".runtime/python/Lib/site-packages/cryptography/__init__.py"):
                rep.check(need in rels, f"[{label}] 含 {need}")

        # bootstrap / 公钥
        if "bootstrap/VERSION" in rels:
            bver = zf.read(prefix + "bootstrap/VERSION").decode("utf-8", errors="replace").strip()
            rep.check(bver == manifest.get("min_bootstrap"), f"[{label}] bootstrap/VERSION 与 manifest.min_bootstrap 一致", ok_detail=bver, fail_detail=f"bootstrap={bver!r}, min_bootstrap={manifest.get('min_bootstrap')!r}")
        else:
            bver = ""
        if "bootstrap/keys/release-1.pem" in rels:
            shipped_pem = zf.read(prefix + "bootstrap/keys/release-1.pem")
            local_pem_path = PUBLIC_KEY_DIR / "release-1.pem"
            rep.check(
                local_pem_path.is_file() and shipped_pem == local_pem_path.read_bytes(),
                f"[{label}] 包内公钥与仓库 bootstrap/keys/release-1.pem 完全一致",
            )
            rep.check(b"PRIVATE KEY" not in shipped_pem, f"[{label}] 包内公钥不含私钥内容")
        key_like = sorted(rel for rel in rels if rel.startswith("bootstrap/keys/") and rel != "bootstrap/keys/release-1.pem")
        rep.check(not key_like, f"[{label}] bootstrap/keys/ 下只有 release-1.pem", fail_detail=f"多余: {key_like}")

        # installed.json
        installed: dict[str, Any] = {}
        if ".update/installed.json" in rels:
            try:
                installed = json.loads(zf.read(prefix + ".update/installed.json").decode("utf-8"))
                rep.check(isinstance(installed, dict), f"[{label}] .update/installed.json 为 JSON 对象")
            except Exception as exc:  # noqa: BLE001
                rep.fail(f"[{label}] .update/installed.json 可解析", f"{type(exc).__name__}: {exc}")
                installed = {}
        if installed:
            rep.check(installed.get("schema") == 1, f"[{label}] installed.schema == 1", fail_detail=f"实际 {installed.get('schema')!r}")
            rep.check(installed.get("version") == version, f"[{label}] installed.version == manifest.version", ok_detail=str(version), fail_detail=f"实际 {installed.get('version')!r}")
            rep.check(
                installed.get("bootstrap_version") == bver,
                f"[{label}] installed.bootstrap_version == 包内 bootstrap/VERSION",
                ok_detail=bver,
                fail_detail=f"installed={installed.get('bootstrap_version')!r}, bootstrap={bver!r}",
            )
            expected_rt = None if lite else runtime_id
            rep.check(
                installed.get("runtime_id") == expected_rt,
                f"[{label}] installed.runtime_id == {'null' if lite else 'manifest.runtime.id'}",
                ok_detail=repr(expected_rt),
                fail_detail=f"实际 {installed.get('runtime_id')!r}",
            )
            rep.check(installed.get("db_schema") == 1, f"[{label}] installed.db_schema == 1", fail_detail=f"实际 {installed.get('db_schema')!r}")
            rep.check(
                _is_str(installed.get("installed_at")) and _parse_utc_z(installed.get("installed_at", "")),
                f"[{label}] installed.installed_at 为 UTC ISO Z",
                ok_detail=str(installed.get("installed_at")),
                fail_detail=f"实际 {installed.get('installed_at')!r}",
            )
            # config_hashes 必须精确等于包内 config/ 顶层 yaml/yml/json 的 sha256
            expected_hashes: dict[str, str] = {}
            for rel in sorted(rels):
                if not rel.startswith("config/"):
                    continue
                name = rel[len("config/"):]
                if "/" in name or not name.lower().endswith((".yaml", ".yml", ".json")):
                    continue
                expected_hashes[rel] = _sha256_bytes(zf.read(prefix + rel))
            rep.check(
                installed.get("config_hashes") == expected_hashes,
                f"[{label}] installed.config_hashes 与包内 config 顶层 *.yaml/*.yml/*.json 的 sha256 完全一致（含 update.json）",
                fail_detail=(
                    f"仅 installed 有: {sorted(set(installed.get('config_hashes') or {}) - set(expected_hashes))}; "
                    f"仅包内有: {sorted(set(expected_hashes) - set(installed.get('config_hashes') or {}))}; "
                    f"值不一致: {sorted(k for k in set(expected_hashes) & set(installed.get('config_hashes') or {}) if expected_hashes[k] != (installed.get('config_hashes') or {}).get(k))}"
                ),
            )
            rep.check(
                set(expected_hashes) == {"config/settings.yaml", "config/boards.yaml", "config/taxonomy.yaml", "config/update.json"},
                f"[{label}] installed.config_hashes 覆盖 settings/boards/taxonomy/update 四个配置",
                fail_detail=f"实际键: {sorted(expected_hashes)}",
            )
            # 包内 config/update.json 必须是合法 JSON 且默认不指向某个固定地址（发布时留空）
            if "config/update.json" in rels:
                try:
                    upd_cfg = json.loads(zf.read(prefix + "config/update.json").decode("utf-8"))
                    rep.check(isinstance(upd_cfg, dict) and "manifest_url" in upd_cfg, f"[{label}] config/update.json 含 manifest_url 字段")
                except Exception as exc:  # noqa: BLE001
                    rep.fail(f"[{label}] config/update.json 为合法 JSON", f"{type(exc).__name__}: {exc}")

        # docs/UPDATE.md 非空
        if "docs/UPDATE.md" in rels:
            rep.check(rel_to_info["docs/UPDATE.md"].file_size > 2000, f"[{label}] docs/UPDATE.md 非空且完整", ok_detail=f"{rel_to_info['docs/UPDATE.md'].file_size} B")
        if "README.md" in rels:
            rep.check(rel_to_info["README.md"].file_size > 0, f"[{label}] README.md 非空")
        if "使用说明.txt" in rels:
            rep.check(rel_to_info["使用说明.txt"].file_size > 0, f"[{label}] 使用说明.txt 非空")
        # 中文文件名应为 UTF-8 标志
        zh_infos = [info for info in infos if any(ord(ch) > 127 for ch in info.filename)]
        rep.check(bool(zh_infos), f"[{label}] 含中文文件名条目（使用说明.txt/启动.bat）", ok_detail=f"{len(zh_infos)} 个")
        rep.check(
            all(info.flag_bits & 0x800 for info in zh_infos),
            f"[{label}] 中文文件名条目带 UTF-8 标志位",
            fail_detail=f"未置位: {[i.filename for i in zh_infos if not (i.flag_bits & 0x800)][:5]}",
        )
        crc = {rel: info.CRC for rel, info in rel_to_info.items()}
        return {"rels": rels, "crc": crc, "installed": installed, "runtime_entries": len(runtime_entries), "name_count": len(names)}


# ---------------------------------------------------------------------------
# 第 2 部分：本地 HTTP 源 + updater 端到端
# ---------------------------------------------------------------------------
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_bytes(url: str, *, timeout: float = 10.0) -> bytes:
    with _NO_PROXY_OPENER.open(url, timeout=timeout) as resp:  # noqa: S310 - 仅本机 127.0.0.1
        return resp.read()


def _http_get_json(url: str, *, timeout: float = 2.0) -> dict[str, Any]:
    return json.loads(_http_get_bytes(url, timeout=timeout).decode("utf-8"))


class LocalUpdateServer:
    """用子进程启动 scripts/update_server.py；退出时确保终止。"""

    def __init__(self, directory: Path, *, label: str = "") -> None:
        self.directory = directory
        self.label = label
        self.proc: subprocess.Popen[str] | None = None
        self.port: int | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def manifest_url(self) -> str:
        return f"{self.base_url}/stable/manifest.json"

    def __enter__(self) -> "LocalUpdateServer":
        self.port = _free_port()
        cmd = [
            sys.executable,
            str(SERVER_SCRIPT),
            "--dir",
            str(self.directory),
            "--port",
            str(self.port),
            "--quiet",
        ]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.time() + 25.0
        last_error = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise SmokeError(f"update_server 提前退出（rc={self.proc.returncode}）: {self._drain_stderr()}")
            try:
                health = _http_get_json(f"{self.base_url}/health")
                if health.get("status") == "ok" and health.get("service") == SERVICE_NAME:
                    return self
                last_error = f"health 返回异常: {health!r}"
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.15)
        raise SmokeError(f"update_server 未在 25s 内就绪（{self.base_url}）: {last_error}; stderr={self._drain_stderr()}")

    def _drain_stderr(self) -> str:
        if self.proc is None:
            return ""
        try:
            self.proc.terminate()
            _out, err = self.proc.communicate(timeout=5)
            return (err or "").strip()[-800:]
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return ""

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        self.proc = None


def _cli_env() -> dict[str, str]:
    env = os.environ.copy()
    # 本机 127.0.0.1 演练：去掉可能存在的系统代理，避免 updater 的 urllib 走代理。
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key in list(env):
        if key.startswith("RANKWATCH_"):
            env.pop(key, None)
    return env


def run_updater_cli(
    root: Path,
    subcommand: str,
    manifest_url: str | None = None,
    *,
    timeout: float = UPDATER_TIMEOUT,
    extra: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """调用真实 bootstrap/updater_cli.py；返回 (returncode, 解析后的 JSON)。"""
    cmd = [sys.executable, str(UPDATER_CLI), "--root", str(root), subcommand, "--json"]
    if subcommand in ("check", "stage"):
        if manifest_url:
            cmd += ["--manifest-url", manifest_url]
        cmd += ["--keys-dir", str(root / "bootstrap" / "keys"), "--timeout", "15"]
    if extra:
        cmd += extra
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_cli_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise SmokeError(f"updater_cli {subcommand} 超时（>{timeout:.0f}s）") from exc
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    try:
        payload = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError as exc:
        raise SmokeError(
            f"updater_cli {subcommand} 输出不是 JSON（rc={proc.returncode}）: stdout={stdout[-500:]!r} stderr={stderr[-500:]!r}"
        ) from exc
    if not isinstance(payload, dict):
        raise SmokeError(f"updater_cli {subcommand} 输出不是 JSON 对象: {payload!r}")
    if stderr and not payload.get("ok", True):
        payload.setdefault("_stderr", stderr[-500:])
    return proc.returncode, payload


def _extract_install(zip_path: Path, dest: Path, *, with_full_runtime: bool = False) -> Path:
    """把 full/lite 包解压成模拟安装根；默认只取 .runtime/runtime.json（其余 runtime 走更新流程）。"""
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        members: list[zipfile.ZipInfo] = []
        for info in zf.infolist():
            name = info.filename
            if not with_full_runtime and name.startswith("shower-rank/.runtime/") and name != "shower-rank/.runtime/runtime.json":
                continue
            members.append(info)
        zf.extractall(dest, members=members)
    root = dest / "shower-rank"
    if not (root / "VERSION").is_file():
        raise SmokeError(f"解压 {zip_path.name} 后未找到 shower-rank/VERSION")
    return root


def _set_installed(root: Path, **updates: Any) -> dict[str, Any]:
    path = root / ".update" / "installed.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(updates)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def _make_old_install(root: Path, old_version: str) -> None:
    (root / "VERSION").write_text(old_version + "\n", encoding="utf-8")
    _set_installed(root, version=old_version)


def _http_checks(info: dict[str, Any], port: int, rep: Reporter) -> None:
    rep.section("4a. 本地 HTTP 只读更新源（scripts/update_server.py）")
    base = f"http://127.0.0.1:{port}"
    manifest_raw: bytes = info["manifest_raw"]
    update_dir: Path = info["update_dir"]
    app_name = info["manifest"]["app"]["file"]
    app_size = info["manifest"]["app"]["size"]
    try:
        health = _http_get_json(base + "/health")
        rep.check(
            health.get("status") == "ok" and health.get("service") == SERVICE_NAME,
            "GET /health → 200，status=ok",
            ok_detail=f"service={health.get('service')}, time={health.get('time')}",
            fail_detail=f"实际 {health!r}",
        )
        rep.check(
            f"{base}/stable/manifest.json" in (health.get("manifest_urls") or []),
            "GET /health 的 manifest_urls 含 stable/manifest.json",
            ok_detail=f"{base}/stable/manifest.json",
            fail_detail=f"实际 {health.get('manifest_urls')!r}",
        )
    except Exception as exc:  # noqa: BLE001
        rep.fail("GET /health → 200，status=ok", f"{type(exc).__name__}: {exc}")

    try:
        http_manifest = _http_get_bytes(base + "/stable/manifest.json")
        rep.check(http_manifest == manifest_raw, "HTTP 下载的 manifest.json 与磁盘字节逐字节一致")
        http_sig = _http_get_bytes(base + "/stable/manifest.json.sig")
        disk_sig = (update_dir / "manifest.json.sig").read_bytes()
        rep.check(http_sig == disk_sig, "HTTP 下载的 manifest.json.sig 与磁盘一致")
        http_app_head = _http_get_bytes(base + f"/stable/{app_name}")
        rep.check(len(http_app_head) == app_size, "HTTP 下载 app zip 字节数与 manifest.app.size 一致", ok_detail=f"{len(http_app_head)} B")
    except Exception as exc:  # noqa: BLE001
        rep.fail("HTTP 下载 manifest/sig/app 成功", f"{type(exc).__name__}: {exc}")

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        conn.request("HEAD", f"/stable/{app_name}")
        resp = conn.getresponse()
        body = resp.read()
        rep.check(
            resp.status == 200 and resp.getheader("Content-Length") == str(app_size) and body == b"",
            "HEAD app zip → 200、Content-Length=size、无响应体",
            fail_detail=f"status={resp.status}, Content-Length={resp.getheader('Content-Length')}, body_len={len(body)}",
        )
        rep.check(
            resp.getheader("Accept-Ranges") == "bytes",
            "响应含 Accept-Ranges: bytes",
            fail_detail=f"实际 {resp.getheader('Accept-Ranges')!r}",
        )

        conn.request("GET", "/stable/manifest.json", headers={"Range": "bytes=0-15"})
        resp = conn.getresponse()
        body = resp.read()
        rep.check(
            resp.status == 206 and body == manifest_raw[:16] and resp.getheader("Content-Range") == f"bytes 0-15/{len(manifest_raw)}",
            "Range: bytes=0-15 → 206 + Content-Range + 正确切片",
            fail_detail=f"status={resp.status}, Content-Range={resp.getheader('Content-Range')!r}, body={body!r}",
        )

        conn.request("GET", "/stable/manifest.json", headers={"Range": "bytes=999999-"})
        resp = conn.getresponse()
        resp.read()
        rep.check(resp.status == 416, "非法/越界 Range → 416", fail_detail=f"status={resp.status}")

        # 路径穿越/危险路径：全部必须被拒绝（400/404），绝不能返回 200。
        traversal_paths = [
            "/../VERSION",
            "/%2e%2e/VERSION",
            "/stable/..%2f..%2fVERSION",
            "/stable/%2e%2e/%2e%2e/VERSION",
            "/stable/..%5c..%5cVERSION",
            "/.git/config",
            "/stable/manifest.json%00.txt",
            "/C:/Windows/win.ini",
        ]
        leaked: list[str] = []
        for path in traversal_paths:
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            if resp.status not in (400, 403, 404):
                leaked.append(f"{path}→{resp.status}")
        rep.check(not leaked, "路径穿越/隐藏文件/绝对路径请求全部被拒绝（400/404）", fail_detail=f"未拒绝: {leaked}")

        conn.request("POST", "/stable/manifest.json", body=b"{}")
        resp = conn.getresponse()
        resp.read()
        rep.check(resp.status == 405 and resp.getheader("Allow") == "GET, HEAD", "POST 被拒绝 → 405（只读，Allow: GET, HEAD）", fail_detail=f"status={resp.status}, Allow={resp.getheader('Allow')!r}")

        conn.request("GET", "/definitely-not-here")
        resp = conn.getresponse()
        resp.read()
        rep.check(resp.status == 404, "未知路径 → 404", fail_detail=f"status={resp.status}")
    except Exception as exc:  # noqa: BLE001
        rep.fail("HTTP 头/Range/安全请求检查未抛出异常", f"{type(exc).__name__}: {exc}")
    finally:
        conn.close()
# -- 场景 A/B：full 旧安装 ------------------------------------------------
def _scenario_full(info: dict[str, Any], work: Path, manifest_url: str, rep: Reporter) -> Path | None:
    version = info["version"]
    runtime_id = info["runtime_id"]
    app_path = info["app_path"]
    new_boards = _zip_bytes(app_path, "config/boards.yaml")
    new_app_py = _zip_bytes(app_path, "src/rankwatch/app.py")
    marker = b"\n# shower-rank smoke: user edit before upgrade\n"

    rep.section("4b. full 旧安装（模拟 0.2.0）：app-only 更新 + config 迁移 + 回滚")
    try:
        root = _extract_install(info["full_path"], work / "full-a")
        _make_old_install(root, "0.2.0")
        (root / "config" / "boards.yaml").write_bytes((root / "config" / "boards.yaml").read_bytes() + marker)
        user_boards = (root / "config" / "boards.yaml").read_bytes()

        rc, chk = run_updater_cli(root, "check", manifest_url)
        rep.check(
            rc == 0 and chk.get("state") == "available" and chk.get("update_available") is True,
            "[full] check: 0.2.0 发现可用更新 0.3.0",
            ok_detail=f"state={chk.get('state')}, current={chk.get('current_version')}, latest={chk.get('latest_version')}",
            fail_detail=f"rc={rc}, payload={json.dumps(chk, ensure_ascii=False)[:400]}",
        )
        rep.check(
            chk.get("current_version") == "0.2.0" and chk.get("latest_version") == version,
            "[full] check 报告 current_version=0.2.0 / latest_version=" + version,
            fail_detail=f"实际 current={chk.get('current_version')!r}, latest={chk.get('latest_version')!r}",
        )
        rep.check(
            chk.get("needs_runtime") is False and chk.get("requires_full_package") is False,
            "[full] runtime id 相同 → needs_runtime=False、requires_full_package=False",
            fail_detail=f"needs_runtime={chk.get('needs_runtime')!r}, requires_full_package={chk.get('requires_full_package')!r}",
        )
        rep.check(
            chk.get("app_size") == info["manifest"]["app"]["size"],
            "[full] check 报告 app_size 与 manifest 一致",
            ok_detail=f"{chk.get('app_size')} B",
            fail_detail=f"check={chk.get('app_size')!r}, manifest={info['manifest']['app']['size']!r}",
        )

        rc, stg = run_updater_cli(root, "stage", manifest_url)
        rep.check(
            rc == 0 and stg.get("ok") is True and stg.get("version") == version and stg.get("needs_runtime") is False,
            "[full] stage: app-only 暂存成功（不下载 runtime）",
            ok_detail=f"version={stg.get('version')}, needs_runtime={stg.get('needs_runtime')}",
            fail_detail=f"rc={rc}, payload={json.dumps(stg, ensure_ascii=False)[:400]}",
        )
        rep.check(
            (root / ".runtime" / "runtime.json").is_file() and json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8")).get("id") == runtime_id,
            "[full] app-only stage 未改动本地 .runtime",
        )
        staged_runtime = list((root / ".update").glob("**/staging/.runtime"))
        rep.check(not staged_runtime, "[full] app-only stage 的暂存区没有 .runtime/", fail_detail=f"发现: {[str(p) for p in staged_runtime]}")

        rc, applied = run_updater_cli(root, "apply", manifest_url)
        rep.check(
            rc == 0 and applied.get("ok") is True and applied.get("version") == version,
            "[full] apply: 应用更新成功",
            ok_detail=f"version={applied.get('version')}, previous={applied.get('previous_version')}, migrated={applied.get('migrated_config')}",
            fail_detail=f"rc={rc}, payload={json.dumps(applied, ensure_ascii=False)[:400]}",
        )
        rep.check((root / "VERSION").read_text(encoding="utf-8").strip() == version, "[full] apply 后根目录 VERSION == " + version, fail_detail=f"实际 {(root / 'VERSION').read_text(encoding='utf-8').strip()!r}")
        inst = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
        rep.check(
            inst.get("version") == version and inst.get("runtime_id") == runtime_id,
            "[full] apply 后 .update/installed.json: version 新版本、runtime_id 保持 manifest.runtime.id",
            ok_detail=f"version={inst.get('version')}, runtime_id={inst.get('runtime_id')}",
            fail_detail=f"version={inst.get('version')!r}, runtime_id={inst.get('runtime_id')!r}",
        )
        rep.check(
            (root / "config" / "boards.yaml").read_bytes() == new_boards,
            "[full] 升级后 config/boards.yaml 为新包内容（旧 config 被整体替换）",
        )
        migrated = root / "data" / "config" / "boards.yaml"
        rep.check(
            migrated.is_file() and user_boards in migrated.read_bytes(),
            "[full] 用户改过的 config 已迁移到 data/config/boards.yaml（installed.config_hashes 生效）",
            fail_detail=f"migrated_exists={migrated.is_file()}",
        )
        rep.check(
            "config/boards.yaml" in (applied.get("migrated_config") or []),
            "[full] apply 报告 migrated_config 含 config/boards.yaml",
            fail_detail=f"实际 {applied.get('migrated_config')!r}",
        )
        rep.check(
            (root / "src" / "rankwatch" / "app.py").read_bytes() == new_app_py,
            "[full] 升级后 src/rankwatch/app.py 与新包一致",
        )
        rep.check(
            (root / "bootstrap" / "keys" / "release-1.pem").read_bytes() == (PUBLIC_KEY_DIR / "release-1.pem").read_bytes(),
            "[full] 升级后 bootstrap/ 公钥保持发布公钥",
        )

        rc, rb = run_updater_cli(root, "rollback", manifest_url)
        rep.check(
            rc == 0 and rb.get("ok") is True and rb.get("rolled_back") is True and rb.get("version") == "0.2.0",
            "[full] rollback: 回滚到 0.2.0 成功",
            ok_detail=f"version={rb.get('version')}, from={rb.get('from_version')}",
            fail_detail=f"rc={rc}, payload={json.dumps(rb, ensure_ascii=False)[:400]}",
        )
        rep.check((root / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0", "[full] rollback 后 VERSION 回到 0.2.0", fail_detail=f"实际 {(root / 'VERSION').read_text(encoding='utf-8').strip()!r}")
        old_inst = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
        rep.check(old_inst.get("version") == "0.2.0", "[full] rollback 后 installed.version 回到 0.2.0", fail_detail=f"实际 {old_inst.get('version')!r}")
        rep.check(
            (root / "config" / "boards.yaml").read_bytes() == user_boards,
            "[full] rollback 恢复旧 config（含用户修改）",
            fail_detail="config/boards.yaml 与回滚前用户版本不一致",
        )
    except Exception as exc:  # noqa: BLE001
        rep.fail("[full] app-only/rollback 场景未抛出异常", f"{type(exc).__name__}: {exc}")
        return None

    # -- 场景 B：runtime id 不同 → 触发 .runtime 整目录替换，再回滚 ----------
    rep.section("4c. full 旧安装（runtime id 不同）：runtime 整目录替换 + 新 runtime 自检 + 回滚")
    old_runtime_id = runtime_id + "-old"
    try:
        # 场景 A 已回滚到 0.2.0；把本地 runtime id 与 installed.runtime_id 一起改成旧值。
        rt_meta_path = root / ".runtime" / "runtime.json"
        rt_meta = json.loads(rt_meta_path.read_text(encoding="utf-8"))
        rt_meta["id"] = old_runtime_id
        rt_meta_path.write_text(json.dumps(rt_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _set_installed(root, runtime_id=old_runtime_id)

        rc, chk = run_updater_cli(root, "check", manifest_url)
        rep.check(
            rc == 0 and chk.get("state") == "available" and chk.get("needs_runtime") is True and chk.get("requires_full_package") is False,
            "[full] runtime id 不同 → check.needs_runtime=True 且可在线更新（requires_full_package=False）",
            ok_detail=f"needs_runtime={chk.get('needs_runtime')}, runtime_size={chk.get('runtime_size')}",
            fail_detail=f"rc={rc}, state={chk.get('state')!r}, needs_runtime={chk.get('needs_runtime')!r}, requires_full={chk.get('requires_full_package')!r}, error={chk.get('error')!r}",
        )
        rep.check(
            chk.get("runtime_size") == info["manifest"]["runtime"]["size"],
            "[full] check 报告 runtime_size 与 manifest 一致",
            ok_detail=f"{chk.get('runtime_size')} B",
            fail_detail=f"check={chk.get('runtime_size')!r}, manifest={info['manifest']['runtime']['size']!r}",
        )

        rc, stg = run_updater_cli(root, "stage", manifest_url)
        rep.check(
            rc == 0 and stg.get("ok") is True and stg.get("needs_runtime") is True and stg.get("version") == version,
            "[full] stage: 下载 app + runtime 并暂存成功",
            ok_detail=f"version={stg.get('version')}, needs_runtime={stg.get('needs_runtime')}",
            fail_detail=f"rc={rc}, payload={json.dumps(stg, ensure_ascii=False)[:400]}",
        )

        rc, applied = run_updater_cli(root, "apply", manifest_url)
        rep.check(
            rc == 0 and applied.get("ok") is True and applied.get("version") == version and applied.get("needs_runtime") is True,
            "[full] apply: runtime 更新成功",
            ok_detail=f"version={applied.get('version')}, needs_runtime={applied.get('needs_runtime')}",
            fail_detail=f"rc={rc}, payload={json.dumps(applied, ensure_ascii=False)[:400]}",
        )
        rep.check((root / "VERSION").read_text(encoding="utf-8").strip() == version, "[full] runtime 更新后 VERSION == " + version)
        new_rt_path = root / ".runtime" / "runtime.json"
        new_rt = json.loads(new_rt_path.read_text(encoding="utf-8")) if new_rt_path.is_file() else {}
        rep.check(
            new_rt.get("id") == runtime_id,
            "[full] .runtime 已整目录替换：runtime.json id == manifest.runtime.id",
            ok_detail=str(new_rt.get("id")),
            fail_detail=f"实际 {new_rt.get('id')!r}, 期望 {runtime_id!r}",
        )
        rep.check((root / ".runtime" / "python" / "python.exe").is_file(), "[full] 新 .runtime/python/python.exe 存在")
        new_inst = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
        rep.check(
            new_inst.get("runtime_id") == runtime_id and new_inst.get("version") == version,
            "[full] runtime 更新后 installed.runtime_id/version 已更新",
            ok_detail=f"runtime_id={new_inst.get('runtime_id')}, version={new_inst.get('version')}",
            fail_detail=f"runtime_id={new_inst.get('runtime_id')!r}, version={new_inst.get('version')!r}",
        )
        portable_python = root / ".runtime" / "python" / "python.exe"
        if portable_python.is_file():
            proc = subprocess.run(
                [str(portable_python), "-c", "import cryptography, cffi, ssl, sqlite3; print(cryptography.__version__)"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            rep.check(
                proc.returncode == 0 and bool((proc.stdout or "").strip()),
                "[full] 更新后的 .runtime/python/python.exe 可运行并 import cryptography, cffi, ssl, sqlite3",
                ok_detail=f"cryptography {(proc.stdout or '').strip()}",
                fail_detail=f"rc={proc.returncode}, stderr={(proc.stderr or '')[-500:]!r}",
            )
        else:
            rep.fail("[full] 更新后的 .runtime/python/python.exe 可运行", "python.exe 不存在")

        rc, rb = run_updater_cli(root, "rollback", manifest_url)
        rep.check(
            rc == 0 and rb.get("ok") is True and rb.get("rolled_back") is True and rb.get("version") == "0.2.0",
            "[full] runtime 更新后可 rollback 到 0.2.0",
            ok_detail=f"from={rb.get('from_version')}",
            fail_detail=f"rc={rc}, payload={json.dumps(rb, ensure_ascii=False)[:400]}",
        )
        rb_rt_path = root / ".runtime" / "runtime.json"
        rb_rt = json.loads(rb_rt_path.read_text(encoding="utf-8")) if rb_rt_path.is_file() else {}
        rep.check(
            rb_rt.get("id") == old_runtime_id,
            "[full] rollback 恢复旧 runtime 快照（runtime.json id 回到旧值）",
            ok_detail=str(rb_rt.get("id")),
            fail_detail=f"实际 {rb_rt.get('id')!r}, 期望 {old_runtime_id!r}",
        )
        rep.check((root / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0", "[full] runtime rollback 后 VERSION 回到 0.2.0")
        rep.check(
            (root / "config" / "boards.yaml").read_bytes() == user_boards,
            "[full] runtime rollback 后旧 config 同样恢复",
        )
    except Exception as exc:  # noqa: BLE001
        rep.fail("[full] runtime 替换/回滚场景未抛出异常", f"{type(exc).__name__}: {exc}")
    return root


# -- 场景 C：lite 旧安装 ----------------------------------------------------
def _scenario_lite(info: dict[str, Any], work: Path, manifest_url: str, rep: Reporter) -> Path | None:
    version = info["version"]
    new_app_py = _zip_bytes(info["app_path"], "src/rankwatch/app.py")
    rep.section("4d. lite 旧安装（无 .runtime，模拟 0.2.0）：不下载 runtime 的应用更新")
    try:
        root = _extract_install(info["lite_path"], work / "lite")
        _make_old_install(root, "0.2.0")
        rep.check(not (root / ".runtime").exists(), "[lite] 旧安装不含 .runtime（installed.runtime_id=null）")
        inst = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
        rep.check(inst.get("runtime_id") is None, "[lite] installed.runtime_id == null")

        rc, chk = run_updater_cli(root, "check", manifest_url)
        rep.check(
            rc == 0 and chk.get("state") == "available" and chk.get("needs_runtime") is False and chk.get("current_version") == "0.2.0",
            "[lite] check: 发现 0.3.0，且不需下载 runtime",
            ok_detail=f"state={chk.get('state')}, needs_runtime={chk.get('needs_runtime')}",
            fail_detail=f"rc={rc}, payload={json.dumps(chk, ensure_ascii=False)[:400]}",
        )
        rc, stg = run_updater_cli(root, "stage", manifest_url)
        rep.check(
            rc == 0 and stg.get("ok") is True and stg.get("needs_runtime") is False and stg.get("version") == version,
            "[lite] stage: 仅下载 app 并暂存成功",
            ok_detail=f"version={stg.get('version')}, needs_runtime={stg.get('needs_runtime')}",
            fail_detail=f"rc={rc}, payload={json.dumps(stg, ensure_ascii=False)[:400]}",
        )
        rep.check(not (root / ".runtime").exists(), "[lite] stage 后仍无 .runtime/")
        rc, applied = run_updater_cli(root, "apply", manifest_url)
        rep.check(
            rc == 0 and applied.get("ok") is True and applied.get("version") == version,
            "[lite] apply: 应用更新成功",
            ok_detail=f"version={applied.get('version')}, previous={applied.get('previous_version')}",
            fail_detail=f"rc={rc}, payload={json.dumps(applied, ensure_ascii=False)[:400]}",
        )
        rep.check((root / "VERSION").read_text(encoding="utf-8").strip() == version, "[lite] apply 后 VERSION == " + version)
        rep.check(not (root / ".runtime").exists(), "[lite] 更新后仍不产生 .runtime/")
        new_inst = json.loads((root / ".update" / "installed.json").read_text(encoding="utf-8"))
        rep.check(
            new_inst.get("version") == version and new_inst.get("runtime_id") is None,
            "[lite] 更新后 installed.version 更新、runtime_id 仍为 null",
            ok_detail=f"version={new_inst.get('version')}, runtime_id={new_inst.get('runtime_id')!r}",
            fail_detail=f"version={new_inst.get('version')!r}, runtime_id={new_inst.get('runtime_id')!r}",
        )
        rep.check(
            (root / "src" / "rankwatch" / "app.py").read_bytes() == new_app_py,
            "[lite] 更新后 src/rankwatch/app.py 与新包一致",
        )
        return root
    except Exception as exc:  # noqa: BLE001
        rep.fail("[lite] 场景未抛出异常", f"{type(exc).__name__}: {exc}")
        return None


# -- 场景 D：篡改 manifest 验签失败 ----------------------------------------
def _scenario_tampered(info: dict[str, Any], work: Path, lite_root: Path | None, rep: Reporter) -> None:
    rep.section("4e. 安全：篡改 manifest 后 updater 必须拒绝")
    raw: bytes = info["manifest_raw"]
    tampered = raw.replace(b'"shower-rank"', b'"shower-rink"', 1)
    if tampered == raw:
        tampered = raw + b" "
    tamper_dir = work / "tampered"
    (tamper_dir / "stable").mkdir(parents=True, exist_ok=True)
    (tamper_dir / "stable" / "manifest.json").write_bytes(tampered)
    (tamper_dir / "stable" / "manifest.json.sig").write_bytes((info["update_dir"] / "manifest.json.sig").read_bytes())
    target_root = lite_root or _extract_install(info["lite_path"], work / "tamper-root")

    try:
        with LocalUpdateServer(tamper_dir, label="tampered") as srv:
            rc, chk = run_updater_cli(target_root, "check", srv.manifest_url)
        state = chk.get("state")
        err = str(chk.get("error") or "")
        rep.check(
            state == "error" and not chk.get("update_available") and not chk.get("available", False),
            "[安全] 篡改 manifest 被拒绝：state=error、update_available 非真",
            ok_detail=f"state={state}",
            fail_detail=f"rc={rc}, state={state!r}, update_available={chk.get('update_available')!r}, error={err!r}",
        )
        rep.check(
            any(token in err.lower() for token in ("签", "signature", "verify", "invalid")),
            "[安全] 错误信息明确指出验签/签名失败",
            ok_detail=err[:120],
            fail_detail=f"error={err!r}",
        )
    except Exception as exc:  # noqa: BLE001
        rep.fail("[安全] 篡改 manifest 场景未抛出异常", f"{type(exc).__name__}: {exc}")


def run_e2e(info: dict[str, Any], rep: Reporter, *, skip_updater: bool, require_updater: bool, keep_tmp: bool) -> None:
    rep.section("4. 本地 HTTP 更新源与 updater 端到端")
    if skip_updater:
        rep.skip("updater 端到端演练", "由 --skip-updater 跳过（仅做静态产物校验）")
        return
    if not UPDATER_CLI.is_file():
        message = f"未找到 {UPDATER_CLI}"
        if require_updater:
            rep.fail("bootstrap/updater_cli.py 可用", message)
        else:
            rep.skip("updater 端到端演练", message + "；跳过（updater 就绪后重跑本脚本即可）")
        return
    if not info["full_path"] or not info["lite_path"]:
        rep.skip("updater 端到端演练", "缺少 full 或 lite 包，无法模拟旧安装（验收源请加 --skip-updater）")
        return
    if not SERVER_SCRIPT.is_file():
        rep.fail("scripts/update_server.py 可用", f"未找到 {SERVER_SCRIPT}")
        return

    work = Path(tempfile.mkdtemp(prefix="shower-smoke-"))
    info = dict(info)
    try:
        # --dir 指向 update/（其下为 stable/），这样 URL 与生产一致：/stable/manifest.json。
        with LocalUpdateServer(info["release_dir"] / "update", label="stable") as srv:
            rep.ok("update_server.py 已启动（127.0.0.1 临时端口）", f"{srv.base_url} → {info['update_dir']}")
            _http_checks(info, srv.port or 0, rep)
            _scenario_full(info, work, srv.manifest_url, rep)
            lite_root = _scenario_lite(info, work, srv.manifest_url, rep)
            _scenario_tampered(info, work, lite_root, rep)
    except Exception as exc:  # noqa: BLE001
        rep.fail("端到端演练环境未抛出异常", f"{type(exc).__name__}: {exc}")
    finally:
        if keep_tmp:
            rep.warn("临时演练目录已保留", str(work))
        else:
            _rmtree(work)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update_smoke.py",
        description="shower-rank 更新发布冒烟：构建产物校验 + 本地 HTTP 源 + updater 端到端（check/stage/apply/rollback）",
    )
    parser.add_argument(
        "--release-dir",
        default=str(DEFAULT_RELEASE_DIR),
        help=f"发布输出目录（含 update/stable 与 full/lite zip；默认 {DEFAULT_RELEASE_DIR}）",
    )
    parser.add_argument("--expected-version", default=None, help="期望的 manifest 版本（默认：默认 release 目录时取项目 VERSION；其他目录不强制）")
    parser.add_argument("--skip-updater", action="store_true", help="只做构建产物静态校验，不启动本地 HTTP / updater 端到端")
    parser.add_argument("--require-updater", action="store_true", help="updater_cli.py 缺失时判失败（默认跳过并给警告）")
    parser.add_argument("--allow-missing-packages", action="store_true", help="full/lite 包缺失时只警告不判失败（用于只含 app/runtime 的验收源）")
    parser.add_argument("--keep-temp", action="store_true", help="保留临时演练目录（含解压的旧安装、数据与回滚快照）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON（不打印逐项日志）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Windows 控制台默认代码页（如 cp936）下中文会乱码；统一按 UTF-8 输出。
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure") and (stream.encoding or "").lower() != "utf-8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    release_dir = Path(args.release_dir).expanduser().resolve()
    rep = Reporter(json_mode=args.json)

    def finish(code: int) -> int:
        counts = rep.counts()
        if args.json:
            payload = {
                "ok": counts["fail"] == 0,
                "release_dir": str(release_dir),
                "summary": counts,
                "records": rep.records,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("\n" + "=" * 72)
            print(f"结果：{counts['pass']} 通过 / {counts['fail']} 失败 / {counts['skip']} 跳过 / {counts['warn']} 警告")
            failures = [rec for rec in rep.records if rec["status"] == "fail"]
            if failures:
                print("失败项：")
                for rec in failures:
                    print(f"  - [{rec['section']}] {rec['check']}" + (f": {rec['detail']}" if rec["detail"] else ""))
            print("=" * 72)
        return code

    if not release_dir.is_dir():
        rep.section("前置检查")
        rep.fail("release 目录存在", f"未找到 {release_dir}")
        return finish(2)

    expected_version = args.expected_version
    if expected_version is None and release_dir == DEFAULT_RELEASE_DIR.resolve():
        version_file = PROJECT_ROOT / "VERSION"
        if version_file.is_file():
            expected_version = version_file.read_text(encoding="utf-8").strip()

    try:
        info = verify_release(release_dir, expected_version, rep)
    except SmokeError as exc:
        rep.section("静态产物校验")
        rep.fail("构建产物可校验", str(exc))
        return finish(1)

    # full/lite 缺失时：默认判失败（发布必须齐全），--allow-missing-packages 降级为警告。
    if not args.allow_missing_packages:
        rep.section("3. full / lite 安装包")
        if info.get("full_path") is None:
            rep.fail("full 安装包存在", f"缺少 {info['release_dir'] / ('shower-rank-v' + info['version'] + '.zip')}（如只校验验收源请加 --allow-missing-packages）")
        if info.get("lite_path") is None:
            rep.fail("lite 安装包存在", f"缺少 {info['release_dir'] / ('shower-rank-v' + info['version'] + '-lite.zip')}（如只校验验收源请加 --allow-missing-packages）")
    else:
        if info.get("full_path") is None or info.get("lite_path") is None:
            rep.section("3. full / lite 安装包")
            rep.warn("full/lite 包缺失", "由 --allow-missing-packages 允许（验收源只有 update/stable）")

    run_e2e(info, rep, skip_updater=args.skip_updater, require_updater=args.require_updater, keep_tmp=args.keep_temp)

    counts = rep.counts()
    return finish(0 if counts["fail"] == 0 else 1)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[update-smoke] 用户中断", file=sys.stderr)
        raise SystemExit(130)
