#!/usr/bin/env python3
"""shower-rank 发布侧构建工具（v0.3.0 起）。

功能：
  * init-key : 生成 Ed25519 发布签名密钥对（私钥放在仓库外，公钥放入 bootstrap/keys/）。
  * build    : 构建 app / runtime / full / lite 四种 zip，写更新源 manifest.json、
               manifest.json.sig 以及 release/SHA256SUMS.txt（默认动作）。

用法（在项目根或任意目录均可）::

    python scripts/build_release.py init-key
    python scripts/build_release.py build
    python scripts/build_release.py build --notes "修复若干问题" --skip-lite
    python scripts/build_release.py --version 0.3.0 --private-key D:\\keys\\release-1.key

约定（与 docs/UPDATE.md、bootstrap/updater.py 保持一致）：
  * 更新源目录: <out-dir>/update/stable/，包含
        manifest.json, manifest.json.sig, app-<version>.zip, runtime-<runtime_id>.zip
  * manifest.json 的签名 = Ed25519 对 manifest.json 原始字节的签名，.sig 为其 base64（单行）。
  * 私钥默认位于仓库外: <workspace>/release-keys/release-1.key
    公钥默认位于: <project>/bootstrap/keys/release-1.pem
  * 完整包 <out-dir>/shower-rank-v<version>.zip 顶层为 shower-rank/，内置 .runtime 与
    .update/installed.json；轻量包 <out-dir>/shower-rank-v<version>-lite.zip 不含 .runtime。

脚本仅依赖 Python 标准库 + cryptography（发布机上安装 requirements.txt 即可）。
所有 zip 均用 zipfile 写入（UTF-8 文件名、显式跳过 __pycache__ 等缓存），不依赖 shell 压缩。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

try:  # 让中文输出在 Windows 管道/重定向下也保持 UTF-8
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:  # pragma: no cover - 老版本 Python / 非标准流
    pass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

# ---------------------------------------------------------------------------
# 常量与默认路径
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PRIVATE_KEY = PROJECT_ROOT.parent / "release-keys" / "release-1.key"
DEFAULT_PUBLIC_KEY = PROJECT_ROOT / "bootstrap" / "keys" / "release-1.pem"
DEFAULT_RUNTIME_DIR = PROJECT_ROOT / ".runtime"
DEFAULT_OUT_DIR = PROJECT_ROOT.parent / "release"

PRODUCT = "shower-rank"
CHANNEL = "stable"
KEY_ID = "release-1"
MIN_BOOTSTRAP = "0.3.0"
DB_SCHEMA = 1
MANIFEST_SCHEMA = 1
PACKAGE_TOP = "shower-rank"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")

# 打包时永远跳过的目录名（任意层级），以及额外的顶层排除项。
CACHE_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".ipynb_checkpoints",
}
NEVER_DIR_NAMES = CACHE_DIR_NAMES | {
    ".git",
    ".venv",
    ".hg",
    ".svn",
    "node_modules",
    "release-keys",
}
# 打包 runtime（runtime zip 与 full 包内的 .runtime）时额外跳过的目录：
# streamlit 自带的 `.agents/skills` 技能文档不是运行所需，且其深层路径接近
# Windows MAX_PATH=260（长安装根 + 更新暂存目录下会超限）；两处必须用同一集合，
# 保证 runtime zip 与 full 包的 `.runtime` 文件集完全一致。
RUNTIME_SKIP_DIR_NAMES = CACHE_DIR_NAMES | {".agents"}
# 根级目录/文件白名单：full/lite 只收集这些内容，天然排除 data/.update/.venv/.git/release。
PAYLOAD_ROOT_FILES = [
    "VERSION",
    "README.md",
    "使用说明.txt",
    "pyproject.toml",
    "requirements.txt",
    ".gitignore",
    ".gitattributes",
    "start.bat",
    "启动.bat",
]
# 完整包/精简包只分发运行所需内容。按 Lead 最终确认（2026-12-23）：
# tests/ 与 scripts/ 属于开发/发布侧工具，不进 full/lite 包（updater 的 APP 白名单同样不含它们）。
PAYLOAD_DIRS = ["bootstrap", "config", "docs", "src"]
RUNTIME_DIRNAME = ".runtime"
INSTALLED_REL = ".update/installed.json"
# 仅允许出现在顶层包的目录名（任意层级出现都视为泄漏）。
PACKAGE_TOP_FORBIDDEN = {
    "data",
    ".update",
    "release",
    ".venv",
    ".git",
    "tests",
    "scripts",
    "release-keys",
}

# app zip 白名单
APP_ROOT_FILES = ["VERSION", "README.md", "使用说明.txt"]
APP_CONFIG_GLOBS = ["*.yaml"]
APP_CONFIG_FILES = ["config/update.json"]
APP_DIRS = ["src/rankwatch", "docs"]

SKIP_FILE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
SKIP_FILE_SUFFIXES = {".pyc", ".pyo", ".log", ".tmp", ".bak", "~"}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
class BuildError(RuntimeError):
    """构建/密钥操作的预期错误（打印友好信息并以非零退出）。"""


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num} B"


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _to_posix(rel: Path) -> str:
    return rel.as_posix()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_version(root: Path) -> str:
    version_file = root / "VERSION"
    if not version_file.is_file():
        raise BuildError(
            f"未找到 {version_file}；请先由发布负责人创建 VERSION（例如写入 0.3.0）。"
        )
    version = version_file.read_text(encoding="utf-8-sig").strip()
    if not VERSION_RE.match(version):
        raise BuildError(f"VERSION 内容不是合法版本号: {version!r}（期望形如 0.3.0）")
    return version


def read_bootstrap_version(root: Path, fallback: str) -> str:
    path = root / "bootstrap" / "VERSION"
    if path.is_file():
        value = path.read_text(encoding="utf-8-sig").strip()
        if VERSION_RE.match(value):
            return value
    return fallback


# ---------------------------------------------------------------------------
# 密钥：生成、加载、验签
# ---------------------------------------------------------------------------
def load_private_key(path: Path) -> Ed25519PrivateKey:
    if not path.is_file():
        raise BuildError(
            f"未找到签名私钥: {path}\n"
            "首次发布请先运行: python scripts/build_release.py init-key\n"
            "（私钥必须保存在仓库外，默认 D:\\deepseek-harness\\default-workspace\\release-keys\\release-1.key）"
        )
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except Exception as exc:  # noqa: BLE001 - 给出可读错误
        raise BuildError(f"无法解析签名私钥 {path}: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise BuildError(f"签名私钥 {path} 不是 Ed25519 密钥")
    return key


def load_public_key(path: Path) -> Ed25519PublicKey:
    if not path.is_file():
        raise BuildError(
            f"未找到验签公钥: {path}\n"
            "请先运行: python scripts/build_release.py init-key（或在发布包中恢复 bootstrap/keys/release-1.pem）"
        )
    try:
        key = serialization.load_pem_public_key(path.read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise BuildError(f"无法解析公钥 {path}: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise BuildError(f"公钥 {path} 不是 Ed25519 密钥")
    return key


def public_pem_from_private(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _check_private_key_location(private_key: Path, *, out_dir: Path | None = None) -> None:
    """私钥绝不允许落在项目仓库或发布输出目录内。"""
    resolved = private_key.resolve()
    if _is_within(resolved, PROJECT_ROOT):
        raise BuildError(
            f"拒绝使用位于项目仓库内的私钥: {resolved}\n"
            "私钥必须保存在仓库外（默认 <workspace>/release-keys/release-1.key）。"
        )
    if out_dir is not None and _is_within(resolved, out_dir):
        raise BuildError(f"拒绝使用位于发布输出目录内的私钥: {resolved}")
    if resolved.exists() and resolved.is_dir():
        raise BuildError(f"私钥路径是一个目录: {resolved}")


def cmd_init_key(args: argparse.Namespace) -> int:
    private_path = Path(args.private_key).expanduser().resolve()
    public_path = Path(args.public_key).expanduser().resolve()
    key_id = args.key_id
    _check_private_key_location(private_path)

    existing = [p for p in (private_path, public_path) if p.exists()]
    if existing:
        joined = "\n  ".join(str(p) for p in existing)
        raise BuildError(
            "以下密钥文件已存在，init-key 拒绝覆盖（避免丢失唯一可用的发布私钥）:\n  "
            + joined
            + "\n如确需轮换密钥，请先备份并手动移走旧文件，并阅读 docs/UPDATE.md 的“密钥保管与轮换”章节。"
        )

    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)

    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = public_pem_from_private(private_key)

    # 使用独占创建，避免任何情况下覆盖已有密钥。
    try:
        fd = os.open(str(private_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise BuildError(f"私钥已存在，拒绝覆盖: {private_path}") from exc
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(private_pem)
    except Exception:
        try:
            private_path.unlink()
        except OSError:
            pass
        raise
    try:
        with open(public_path, "xb") as fh:
            fh.write(public_pem)
    except FileExistsError as exc:
        raise BuildError(
            f"公钥已存在，拒绝覆盖: {public_path}（私钥已写入 {private_path}，请核对后手动处理）"
        ) from exc

    # 自检：公钥可被解析且与私钥配对。
    loaded_pub = load_public_key(public_path)
    probe = b"shower-rank-key-selfcheck"
    sig = private_key.sign(probe)
    loaded_pub.verify(sig, probe)

    print("[init-key] 已生成 Ed25519 发布签名密钥对（不会覆盖已有文件）")
    print(f"  key_id      : {key_id}")
    print(f"  private key : {private_path}   <-- 仅保存在仓库外，绝不要提交/上传/打包")
    print(f"  public key  : {public_path}   <-- 随 bootstrap/ 一起分发")
    print("  public key PEM:")
    for line in public_pem.decode("ascii").strip().splitlines():
        print(f"    {line}")
    print("")
    print("提醒：")
    print("  1) 立即把私钥备份到离线安全位置（如密码管理器/加密 U 盘）；丢失私钥将无法再发布可被现有客户端验证的更新。")
    print("  2) 不要执行 git add -f release-keys 或把私钥复制进项目；.gitignore 已排除 .runtime/、release/ 等目录。")
    print("  3) 公钥 bootstrap/keys/release-1.pem 需要提交到仓库并随新安装包分发；轮换密钥需要发布新的 bootstrap。")
    print("  下一步: python scripts/build_release.py build")
    return 0


# ---------------------------------------------------------------------------
# 文件遍历
# ---------------------------------------------------------------------------
def _should_skip_file(name: str) -> bool:
    if name in SKIP_FILE_NAMES:
        return True
    if name.endswith("~"):
        return True
    return any(name.endswith(suffix) for suffix in SKIP_FILE_SUFFIXES)


def _walk_tree(
    base: Path,
    *,
    skip_dir_names: set[str] | None = None,
    skip_paths: Iterable[Path] = (),
    skip_files: bool = True,
) -> list[tuple[str, Path]]:
    """递归收集 base 下普通文件，返回 [(相对 POSIX 路径, 绝对路径)]，按路径排序。

    跳过 skip_dir_names 指定的目录（任意层级）、skip_paths 下的内容以及缓存/临时文件。
    符号链接目录不跟随，避免环与越界。
    """
    base = base.resolve()
    skip_dirs = set(skip_dir_names or ())
    skip_resolved = [p.resolve() for p in skip_paths]
    results: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in dirnames:
            candidate = current / dirname
            if dirname in skip_dirs:
                continue
            if candidate.is_symlink():
                continue
            if any(_is_within(candidate, sp) for sp in skip_resolved):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = sorted(kept_dirs)
        for filename in sorted(filenames):
            if skip_files and _should_skip_file(filename):
                continue
            path = current / filename
            if any(_is_within(path, sp) for sp in skip_resolved):
                continue
            rel = path.relative_to(base)
            results.append((_to_posix(rel), path))
    results.sort(key=lambda item: item[0])
    return results


# ---------------------------------------------------------------------------
# zip 写入
# ---------------------------------------------------------------------------
def _zip_datetime(timestamp: float) -> tuple[int, int, int, int, int, int]:
    """把时间戳转为 zip 可接受的本地时间（>=1980）。"""
    try:
        tm = time.localtime(timestamp)
    except (OverflowError, OSError, ValueError):
        tm = time.localtime()
    year = max(tm.tm_year, 1980)
    return (year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec)


def _add_file_to_zip(
    zf: zipfile.ZipFile,
    arcname: str,
    source: Path,
    *,
    compress_type: int = zipfile.ZIP_DEFLATED,
    date_time: tuple[int, int, int, int, int, int] | None = None,
) -> None:
    try:
        stat = source.stat()
    except OSError as exc:
        raise BuildError(f"无法读取待打包文件 {source}: {exc}") from exc
    if date_time is None:
        date_time = _zip_datetime(stat.st_mtime)
    info = zipfile.ZipInfo(arcname, date_time=date_time)
    info.compress_type = compress_type
    info.external_attr = (0o100644 & 0xFFFF) << 16
    info.create_system = 3  # Unix，保留权限位；Windows 解压器会忽略
    try:
        with open(source, "rb") as src, zf.open(info, "w") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    except OSError as exc:
        raise BuildError(f"写入 zip 条目失败 {arcname}（来自 {source}）: {exc}") from exc


def _add_bytes_to_zip(
    zf: zipfile.ZipFile,
    arcname: str,
    data: bytes,
    *,
    date_time: tuple[int, int, int, int, int, int] | None = None,
) -> None:
    if date_time is None:
        date_time = _zip_datetime(time.time())
    info = zipfile.ZipInfo(arcname, date_time=date_time)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100644 & 0xFFFF) << 16
    info.create_system = 3
    zf.writestr(info, data)


def _atomic_zip_target(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest.with_name(dest.name + ".tmp")


def _replace_atomic(tmp: Path, dest: Path) -> None:
    os.replace(tmp, dest)


# ---------------------------------------------------------------------------
# app zip
# ---------------------------------------------------------------------------
def collect_app_files(root: Path) -> list[tuple[str, Path]]:
    """按白名单收集 app zip 内容：arcname 相对应用根目录（无顶层前缀）。"""
    files: dict[str, Path] = {}

    for rel in APP_ROOT_FILES:
        path = root / rel
        if path.is_file():
            files[rel] = path
    for rel in APP_CONFIG_FILES:
        path = root / rel
        if path.is_file():
            files[rel] = path
    for pattern in APP_CONFIG_GLOBS:
        for path in sorted((root / "config").glob(pattern)):
            if path.is_file():
                files[_to_posix(path.relative_to(root))] = path
    for dirname in APP_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for rel, path in _walk_tree(base, skip_dir_names=CACHE_DIR_NAMES):
            if dirname == "src/rankwatch" and not rel.endswith(".py"):
                continue
            if dirname == "docs" and _should_skip_file(path.name):
                continue
            files[f"{dirname}/{rel}"] = path

    missing = [rel for rel in ("VERSION", "README.md", "使用说明.txt", "config/update.json") if rel not in files]
    if missing:
        raise BuildError("app zip 缺少必需文件: " + ", ".join(missing))
    yaml_files = [key for key in files if key.startswith("config/") and key.endswith(".yaml")]
    if not yaml_files:
        raise BuildError("app zip 未收集到 config/*.yaml")
    return sorted(files.items(), key=lambda item: item[0])


def build_app_zip(root: Path, dest: Path) -> tuple[int, list[str]]:
    files = collect_app_files(root)
    tmp = _atomic_zip_target(dest)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=6) as zf:
            for arcname, path in files:
                _add_file_to_zip(zf, arcname, path)
        _replace_atomic(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest.stat().st_size, [name for name, _ in files]


# ---------------------------------------------------------------------------
# runtime 读取与 runtime zip
# ---------------------------------------------------------------------------
def read_runtime_meta(runtime_dir: Path) -> dict:
    meta_path = runtime_dir / "runtime.json"
    if not meta_path.is_file():
        raise BuildError(
            f"未找到 {meta_path}；便携 runtime 尚未准备。\n"
            "请按 docs/UPDATE.md 的“便携 runtime”章节，从上一版完整包提取 .runtime 并写入 runtime.json。"
        )
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise BuildError(f"无法解析 {meta_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise BuildError(f"{meta_path} 必须是 JSON 对象")
    runtime_id = str(meta.get("id") or "").strip()
    if not runtime_id or not re.match(r"^[A-Za-z0-9._-]+$", runtime_id):
        raise BuildError(f"{meta_path} 中的 id 非法: {runtime_id!r}（只允许字母数字 . _ -）")
    python_exe = runtime_dir / "python" / "python.exe"
    if not python_exe.is_file():
        raise BuildError(f"便携 runtime 缺少 {python_exe}，无法构建 runtime 包")
    return meta


def collect_runtime_files(runtime_dir: Path) -> list[tuple[str, Path]]:
    entries = _walk_tree(runtime_dir, skip_dir_names=RUNTIME_SKIP_DIR_NAMES)
    if not entries:
        raise BuildError(f"便携 runtime 目录为空: {runtime_dir}")
    return entries


def build_runtime_zip(runtime_dir: Path, runtime_id: str, dest: Path) -> tuple[int, int]:
    entries = collect_runtime_files(runtime_dir)
    tmp = _atomic_zip_target(dest)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=6) as zf:
            for rel, path in entries:
                _add_file_to_zip(zf, f"{RUNTIME_DIRNAME}/{rel}", path)
        _replace_atomic(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest.stat().st_size, len(entries)


# ---------------------------------------------------------------------------
# installed.json 与 config_hashes
# ---------------------------------------------------------------------------
def config_hashes(root: Path) -> dict[str, str]:
    """对随包分发的 config/ 文件计算 sha256（键为相对应用根的 POSIX 路径）。

    必须与 bootstrap/updater.py 的 `_config_files` 保持完全一致：只取 config/ 顶层
    的 *.yaml / *.yml / *.json（含 config/update.json），键形如 "config/settings.yaml"，
    值为文件原始字节的 sha256 十六进制。updater 依赖它判断用户改过哪些配置并在升级时
    迁移到 data/config/，因此算法/范围不能随意改动。
    """
    config_dir = root / "config"
    if not config_dir.is_dir():
        return {}
    hashes: dict[str, str] = {}
    for path in sorted(config_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".yaml", ".yml", ".json"}:
            continue
        hashes[f"config/{path.name}"] = sha256_file(path)
    return hashes


def build_installed_json(root: Path, *, version: str, runtime_id: str | None) -> bytes:
    # 字段与顺序严格对齐 Lead 的约定（updater 的 ensure_installed_state 读取这些键）：
    # schema, version, bootstrap_version, runtime_id, db_schema, config_hashes, installed_at
    payload = {
        "schema": 1,
        "version": version,
        "bootstrap_version": read_bootstrap_version(root, version),
        "runtime_id": runtime_id,
        "db_schema": DB_SCHEMA,
        "config_hashes": config_hashes(root),
        "installed_at": _utc_now(),
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# full / lite zip
# ---------------------------------------------------------------------------
def collect_package_files(
    root: Path,
    *,
    include_runtime: bool,
    private_key: Path,
    out_dir: Path,
) -> list[tuple[str, Path]]:
    """收集 full/lite 包内容（不含生成的 .update/installed.json）。"""
    root = root.resolve()
    out_resolved = out_dir.resolve()
    private_resolved = private_key.resolve()
    skip_paths: list[Path] = [out_resolved]
    if _is_within(private_resolved, root):
        skip_paths.append(private_resolved)
    # 防御：任何 release-keys 目录（哪怕仓库内误建）也不打包
    files: dict[str, Path] = {}

    for rel in PAYLOAD_ROOT_FILES:
        path = root / rel
        if path.is_file() and not _is_within(path, out_resolved):
            files[rel] = path
        elif not path.is_file() and rel in {"VERSION", "start.bat", "启动.bat"}:
            # 这些由 Lead/发布负责人维护；缺失时给出警告而不是静默生成。
            print(f"[warn] 顶层文件缺失，未打包: {rel}", file=sys.stderr)

    for dirname in PAYLOAD_DIRS:
        base = root / dirname
        if not base.is_dir():
            print(f"[warn] 目录缺失，未打包: {dirname}/", file=sys.stderr)
            continue
        for rel, path in _walk_tree(base, skip_dir_names=NEVER_DIR_NAMES, skip_paths=skip_paths):
            files[f"{dirname}/{rel}"] = path

    if include_runtime:
        runtime_dir = root / RUNTIME_DIRNAME
        if not runtime_dir.is_dir():
            raise BuildError(f"未找到便携 runtime 目录: {runtime_dir}（构建完整包必需）")
        for rel, path in _walk_tree(runtime_dir, skip_dir_names=RUNTIME_SKIP_DIR_NAMES, skip_paths=skip_paths):
            files[f"{RUNTIME_DIRNAME}/{rel}"] = path

    # 断言：没有任何密钥/缓存/数据/发布目录混入。
    # 注意：只对“包内顶层目录”禁止 data/release/.update 等；runtime 的三方包
    # （如 numpy/_core/tests/data）内部合法地带有名为 data 的子目录，不能误杀。
    for rel in files:
        parts = rel.split("/")
        if parts[0] in PACKAGE_TOP_FORBIDDEN:
            raise BuildError(f"内部错误：不应打包的路径进入包内容: {rel}")
        for part in parts:
            if part in NEVER_DIR_NAMES or part in {".pytest_cache", ".update"}:
                raise BuildError(f"内部错误：不应打包的路径进入包内容: {rel}")
        if rel.lower().endswith((".key", ".p12", ".pfx", ".jks")):
            raise BuildError(f"内部错误：私钥文件不应进入包内容: {rel}")
        if rel.startswith("bootstrap/keys/"):
            key_path = files[rel]
            try:
                key_text = key_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise BuildError(f"无法读取公钥文件 {key_path}: {exc}") from exc
            if "PRIVATE KEY" in key_text:
                raise BuildError(f"内部错误：bootstrap/keys 下只能是公钥，发现私钥内容: {rel}")
            if key_path.suffix.lower() != ".pem":
                raise BuildError(f"内部错误：bootstrap/keys 下只允许 .pem 公钥: {rel}")
    return sorted(files.items(), key=lambda item: item[0])


def build_package_zip(
    root: Path,
    dest: Path,
    *,
    version: str,
    include_runtime: bool,
    runtime_id: str | None,
    private_key: Path,
    out_dir: Path,
) -> tuple[int, int, int]:
    """构建 full/lite 包。返回 (zip 字节数, 文件条目数, .runtime 条目数)。"""
    files = collect_package_files(
        root, include_runtime=include_runtime, private_key=private_key, out_dir=out_dir
    )
    installed = build_installed_json(root, version=version, runtime_id=runtime_id)
    tmp = _atomic_zip_target(dest)
    runtime_entries = 0
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=6) as zf:
            for rel, path in files:
                arcname = f"{PACKAGE_TOP}/{rel}"
                _add_file_to_zip(zf, arcname, path)
                if rel.startswith(RUNTIME_DIRNAME + "/"):
                    runtime_entries += 1
            if include_runtime and runtime_entries == 0:
                raise BuildError("完整包未收集到 .runtime 内容")
            _add_bytes_to_zip(zf, f"{PACKAGE_TOP}/{INSTALLED_REL}", installed)
        _replace_atomic(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest.stat().st_size, len(files) + 1, runtime_entries


# ---------------------------------------------------------------------------
# manifest 与签名
# ---------------------------------------------------------------------------
def build_manifest(
    *,
    version: str,
    notes: str,
    published_at: str,
    app_file: str,
    app_sha256: str,
    app_size: int,
    runtime_id: str,
    runtime_file: str,
    runtime_sha256: str,
    runtime_size: int,
    key_id: str,
    min_bootstrap: str,
    db_schema: int,
) -> dict:
    return {
        "schema": MANIFEST_SCHEMA,
        "product": PRODUCT,
        "channel": CHANNEL,
        "version": version,
        "published_at": published_at,
        "notes": notes,
        "key_id": key_id,
        "min_bootstrap": min_bootstrap,
        "db_schema": db_schema,
        "app": {"file": app_file, "sha256": app_sha256, "size": app_size},
        "runtime": {"id": runtime_id, "file": runtime_file, "sha256": runtime_sha256, "size": runtime_size},
    }


def serialize_manifest(manifest: dict) -> bytes:
    """manifest.json 的权威字节序列化：UTF-8、2 空格缩进、末尾换行、不转义中文。

    签名严格针对这里返回的原始字节；任何重新序列化（键顺序/空格不同）都会导致验签失败。
    """
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def verify_manifest_signature(manifest_bytes: bytes, sig_text: str, public_key: Ed25519PublicKey) -> None:
    sig = base64.b64decode(sig_text.strip(), validate=True)
    if len(sig) != 64:
        raise BuildError(f"签名长度异常: {len(sig)} 字节（Ed25519 应为 64 字节）")
    try:
        public_key.verify(sig, manifest_bytes)
    except InvalidSignature as exc:
        raise BuildError("manifest 签名自检失败：私钥/公钥不匹配或 manifest 字节被改动") from exc


def write_manifest_and_sig(
    update_dir: Path,
    manifest: dict,
    private_key: Ed25519PrivateKey,
    public_key: Ed25519PublicKey,
) -> tuple[bytes, str]:
    manifest_bytes = serialize_manifest(manifest)
    sig = private_key.sign(manifest_bytes)
    sig_text = base64.b64encode(sig).decode("ascii")
    # 自检：用公钥验证即将写出的字节与签名
    verify_manifest_signature(manifest_bytes, sig_text, public_key)

    sig_path = update_dir / "manifest.json.sig"
    manifest_path = update_dir / "manifest.json"
    # 先写签名、后原子替换 manifest：本地静态源下不会出现“新 manifest + 旧签名”的窗口。
    _atomic_write_text(sig_path, sig_text + "\n")
    _atomic_write_bytes(manifest_path, manifest_bytes)
    return manifest_bytes, sig_text


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


# ---------------------------------------------------------------------------
# SHA256SUMS
# ---------------------------------------------------------------------------
def write_sha256sums(out_dir: Path, relative_paths: Sequence[str]) -> Path:
    lines: list[str] = []
    for rel in sorted(set(relative_paths)):
        path = out_dir / Path(*rel.split("/"))
        if not path.is_file():
            continue
        lines.append(f"{sha256_file(path)}  {rel}")
    target = out_dir / "SHA256SUMS.txt"
    _atomic_write_text(target, "\n".join(lines) + "\n")
    return target


# ---------------------------------------------------------------------------
# build 主流程
# ---------------------------------------------------------------------------
def cmd_build(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve() if args.root else PROJECT_ROOT
    if not (root / "src" / "rankwatch").is_dir():
        raise BuildError(f"--root 不是 shower-rank 项目根目录: {root}")
    source_version = read_version(root)
    version = (args.version or "").strip() or source_version
    if not VERSION_RE.match(version):
        raise BuildError(f"--version 非法: {version!r}（期望形如 0.3.0）")
    # 版本一致性：app zip 内的 VERSION 取自源码，而 updater 在 stage 时会强制
    # “app 内 VERSION == manifest.version”。若 --version 与源码 VERSION 不一致，
    # 构建出的清单会被客户端拒装（或导致升级后仍被判定为旧版本），因此直接拒绝。
    if version != source_version:
        raise BuildError(
            f"--version {version} 与源码 VERSION {source_version} 不一致：app zip 内的 VERSION 取自源码，"
            "而 updater 在暂存时会校验“app 内 VERSION == manifest.version”。\n"
            f"  正式发布：请先把 {root / 'VERSION'} 改为 {version} 再构建（并提交 git）。\n"
            f"  验收源（不改正式 VERSION）：复制源码到临时目录，把副本 VERSION 改为 {version}，"
            f"再用 --root <副本> 构建，例如：\n"
            f"    scripts\\build_release.py build --root <副本> --out-dir ..\\release\\acceptance-{version} --skip-full --skip-lite"
        )

    private_key_path = Path(args.private_key).expanduser().resolve()
    public_key_path = Path(args.public_key).expanduser().resolve()
    runtime_dir = Path(args.runtime_dir).expanduser().resolve()
    out_dir = Path(args.out_dir).expanduser().resolve()
    update_dir = out_dir / "update" / args.channel

    _check_private_key_location(private_key_path, out_dir=out_dir)
    if out_dir == root or _is_within(root, out_dir):
        raise BuildError(f"--out-dir 不能是项目根目录或其父目录: {out_dir}")
    if _is_within(runtime_dir, out_dir):
        raise BuildError(f"--runtime-dir 不能位于发布输出目录内: {runtime_dir}")

    private_key = load_private_key(private_key_path)
    public_key = load_public_key(public_key_path)
    # 私钥与公钥必须配对：否则构建出的 manifest 在客户端一定验签失败。
    if public_pem_from_private(private_key) != public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ):
        raise BuildError(
            f"私钥 {private_key_path} 与公钥 {public_key_path} 不匹配；请确认 bootstrap/keys/{args.key_id}.pem 与私钥配对。"
        )
    if args.key_id and args.key_id != "release-1":
        print(f"[warn] key_id={args.key_id!r}，客户端约定默认 key_id 为 release-1；请确认 updater 支持。", file=sys.stderr)

    runtime_meta = read_runtime_meta(runtime_dir)
    runtime_id = str(runtime_meta["id"]).strip()
    runtime_zip_name = f"runtime-{runtime_id}.zip"
    app_zip_name = f"app-{version}.zip"
    full_name = f"{PRODUCT}-v{version}.zip"
    lite_name = f"{PRODUCT}-v{version}-lite.zip"

    full_expected: list[str] = []
    lite_expected: list[str] = []
    missing_expected = [
        rel
        for rel in ("bootstrap/updater.py", "bootstrap/updater_cli.py", "bootstrap/launcher.py", "start.bat", "启动.bat")
        if not (root / rel).is_file()
    ]
    if missing_expected:
        print(
            "[warn] 以下预期随包文件当前缺失（仍继续构建，但最终发布前请确认已补齐并重新构建）: "
            + ", ".join(missing_expected),
            file=sys.stderr,
        )

    started = time.time()
    print(f"[build] product={PRODUCT} channel={args.channel} version={version} key_id={args.key_id}")
    print(f"[build] project root : {root}")
    print(f"[build] runtime dir  : {runtime_dir}  (id={runtime_id}, python={runtime_meta.get('python')})")
    print(f"[build] out dir      : {out_dir}")
    print(f"[build] private key  : {private_key_path}  (仓库外，不会打包)")
    print(f"[build] public key   : {public_key_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    update_dir.mkdir(parents=True, exist_ok=True)

    # 清理本次版本的旧产物，避免残留旧 zip/签名被误上传。
    for stale in (
        update_dir / app_zip_name,
        update_dir / runtime_zip_name,
        update_dir / "manifest.json",
        update_dir / "manifest.json.sig",
        out_dir / full_name,
        out_dir / lite_name,
    ):
        if stale.is_file():
            stale.unlink()

    # 1) app zip
    app_dest = update_dir / app_zip_name
    app_size, app_members = build_app_zip(root, app_dest)
    app_sha = sha256_file(app_dest)
    print(f"[1/4] app zip     : {app_dest.name}  {human_size(app_size)}  {app_size} bytes  ({len(app_members)} files)")

    # 2) runtime zip
    runtime_dest = update_dir / runtime_zip_name
    runtime_size, runtime_members = build_runtime_zip(runtime_dir, runtime_id, runtime_dest)
    runtime_sha = sha256_file(runtime_dest)
    print(
        f"[2/4] runtime zip : {runtime_dest.name}  {human_size(runtime_size)}  {runtime_size} bytes  ({runtime_members} files)"
    )

    # 3) full / lite
    if not args.skip_full:
        full_dest = out_dir / full_name
        size, entries, rt_entries = build_package_zip(
            root,
            full_dest,
            version=version,
            include_runtime=True,
            runtime_id=runtime_id,
            private_key=private_key_path,
            out_dir=out_dir,
        )
        full_expected = [full_name]
        print(
            f"[3/4] full zip    : {full_dest.name}  {human_size(size)}  {size} bytes  "
            f"({entries} entries, .runtime={rt_entries})"
        )
    else:
        print("[3/4] full zip    : skipped (--skip-full)")
    if not args.skip_lite:
        lite_dest = out_dir / lite_name
        size, entries, _ = build_package_zip(
            root,
            lite_dest,
            version=version,
            include_runtime=False,
            runtime_id=None,
            private_key=private_key_path,
            out_dir=out_dir,
        )
        lite_expected = [lite_name]
        print(f"[3/4] lite zip    : {lite_dest.name}  {human_size(size)}  {size} bytes  ({entries} entries, no .runtime)")
    else:
        print("[3/4] lite zip    : skipped (--skip-lite)")

    # 4) manifest + signature
    notes = args.notes
    if getattr(args, "notes_file", None):
        notes = Path(args.notes_file).read_text(encoding="utf-8").strip()
    if notes is None:
        notes = f"shower-rank {version} 发布。"
    published_at = args.published_at or _utc_now()
    manifest = build_manifest(
        version=version,
        notes=notes,
        published_at=published_at,
        app_file=app_zip_name,
        app_sha256=app_sha,
        app_size=app_size,
        runtime_id=runtime_id,
        runtime_file=runtime_zip_name,
        runtime_sha256=runtime_sha,
        runtime_size=runtime_size,
        key_id=args.key_id,
        min_bootstrap=args.min_bootstrap,
        db_schema=args.db_schema,
    )
    manifest_bytes, sig_text = write_manifest_and_sig(update_dir, manifest, private_key, public_key)

    # 发布后立即独立复验：从磁盘重新读回 manifest/sig，用公钥验证签名与哈希。
    disk_manifest = (update_dir / "manifest.json").read_bytes()
    disk_sig = (update_dir / "manifest.json.sig").read_text(encoding="ascii").strip()
    if disk_manifest != manifest_bytes:
        raise BuildError("写出的 manifest.json 与签名时的字节不一致")
    verify_manifest_signature(disk_manifest, disk_sig, public_key)
    disk_obj = json.loads(disk_manifest.decode("utf-8"))
    if (update_dir / disk_obj["app"]["file"]).stat().st_size != disk_obj["app"]["size"]:
        raise BuildError("manifest.app.size 与实际 app zip 不一致")
    if (update_dir / disk_obj["runtime"]["file"]).stat().st_size != disk_obj["runtime"]["size"]:
        raise BuildError("manifest.runtime.size 与实际 runtime zip 不一致")
    if sha256_file(update_dir / disk_obj["app"]["file"]) != disk_obj["app"]["sha256"]:
        raise BuildError("manifest.app.sha256 与实际 app zip 不一致")
    if sha256_file(update_dir / disk_obj["runtime"]["file"]) != disk_obj["runtime"]["sha256"]:
        raise BuildError("manifest.runtime.sha256 与实际 runtime zip 不一致")
    print(
        f"[4/4] manifest    : {update_dir.name}/manifest.json ({len(manifest_bytes)} bytes) + "
        f"manifest.json.sig ({len(sig_text)} chars, Ed25519 验签通过)"
    )

    # 5) SHA256SUMS.txt（只列本次 v<version> 产物；旧版本文件不动）
    sums_entries = [
        f"update/{args.channel}/{app_zip_name}",
        f"update/{args.channel}/{runtime_zip_name}",
        f"update/{args.channel}/manifest.json",
        f"update/{args.channel}/manifest.json.sig",
    ]
    if not args.skip_full:
        sums_entries.append(full_name)
    if not args.skip_lite:
        sums_entries.append(lite_name)
    sums_path = write_sha256sums(out_dir, sums_entries)

    elapsed = time.time() - started
    print("")
    print("构建完成，产物清单：")
    print(f"  {'文件':<46} {'大小':>12}  SHA256")
    for rel in sorted(sums_entries):
        path = out_dir / Path(*rel.split("/"))
        digest = sha256_file(path)
        print(f"  {rel:<46} {human_size(path.stat().st_size):>12}  {digest}")
    print(f"  {'SHA256SUMS.txt':<46} {human_size(sums_path.stat().st_size):>12}  {sha256_file(sums_path)}")
    print("")
    print(f"更新源目录: {update_dir}")
    print("发布到静态 HTTPS 时，请把 update/stable/ 下四个文件保持原相对路径上传（先传 zip 与 .sig，最后传 manifest.json）。")
    print(f"本地演练: python scripts/update_server.py --dir \"{out_dir / 'update'}\" --port 8765")
    print("校验: python scripts/update_smoke.py --release-dir \"" + str(out_dir) + "\"")
    print(f"耗时 {elapsed:.1f}s。签名自检：通过；manifest/app/runtime 大小与 SHA256 自检：通过。")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _add_common_paths(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--private-key",
        default=str(DEFAULT_PRIVATE_KEY),
        help=f"Ed25519 私钥 PEM 路径（必须在仓库外；默认 {DEFAULT_PRIVATE_KEY}）",
    )
    parser.add_argument(
        "--public-key",
        default=str(DEFAULT_PUBLIC_KEY),
        help=f"Ed25519 公钥 PEM 路径（默认 {DEFAULT_PUBLIC_KEY}）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_release.py",
        description="shower-rank 发布构建工具：init-key 生成签名密钥；build 构建 app/runtime/full/lite + 签名 manifest。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python scripts/build_release.py init-key\n"
            "  python scripts/build_release.py build\n"
            "  python scripts/build_release.py build --notes \"新增在线更新\" --skip-lite\n"
            "  python scripts/build_release.py build --version 0.3.0 --runtime-dir .runtime --out-dir ../release\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", metavar="{init-key,build}")

    init_parser = sub.add_parser("init-key", help="生成 Ed25519 发布签名密钥对（已存在则拒绝覆盖）")
    _add_common_paths(init_parser)
    init_parser.add_argument("--key-id", default=KEY_ID, help=f"密钥 ID（默认 {KEY_ID}）")
    init_parser.set_defaults(func=cmd_init_key)

    build_parser_ = sub.add_parser("build", help="构建 app/runtime/full/lite zip、manifest、签名与 SHA256SUMS（默认动作）")
    _add_build_args(build_parser_)
    build_parser_.set_defaults(func=cmd_build)

    # 兼容直接 `build_release.py --notes ...`（无子命令即 build）。
    _add_build_args(parser)
    parser.set_defaults(func=cmd_build, command="build")
    return parser


def _add_build_args(p: argparse.ArgumentParser) -> None:
    _add_common_paths(p)
    p.add_argument("--root", default=None, help=f"项目根目录（默认 {PROJECT_ROOT}）")
    p.add_argument("--version", default=None, help="版本号（默认读取项目根 VERSION）")
    p.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help=f"便携 runtime 目录（默认 {DEFAULT_RUNTIME_DIR}）")
    p.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help=f"发布输出目录（默认 {DEFAULT_OUT_DIR}）")
    p.add_argument("--channel", default=CHANNEL, help=f"更新通道（默认 {CHANNEL}）")
    p.add_argument("--notes", default=None, help="更新说明（写入 manifest.notes；默认自动生成）")
    p.add_argument("--notes-file", default=None, help="从 UTF-8 文本文件读取更新说明（优先于 --notes）")
    p.add_argument("--published-at", default=None, help="覆盖 published_at（UTC ISO Z，默认当前时间）")
    p.add_argument("--key-id", default=KEY_ID, help=f"manifest.key_id（默认 {KEY_ID}）")
    p.add_argument("--min-bootstrap", default=MIN_BOOTSTRAP, help=f"manifest.min_bootstrap（默认 {MIN_BOOTSTRAP}）")
    p.add_argument("--db-schema", type=int, default=DB_SCHEMA, help=f"manifest.db_schema（默认 {DB_SCHEMA}）")
    p.add_argument("--skip-full", action="store_true", help="不构建完整包 shower-rank-v<version>.zip")
    p.add_argument("--skip-lite", action="store_true", help="不构建轻量包 shower-rank-v<version>-lite.zip")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # 没有任何子命令时默认 build（argparse 已设默认 func）。
        args = parser.parse_args(["build", *(argv if argv is not None else sys.argv[1:])])
    try:
        return int(args.func(args))
    except BuildError as exc:
        print(f"[build_release] 错误: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n[build_release] 已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
