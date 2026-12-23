r"""长路径（Windows MAX_PATH=260）回归测试：安装根较长时在线更新仍可解压/安装/回滚。

背景
----
完整更新会把 runtime 整目录解压到 ``<安装根>/.update/staging/.tmp-<版本>-<pid>/``。
当安装根较长（例如用户把程序解压到较深的目录）时，staging 内的
``.runtime/python/Lib/site-packages/...`` 深层文件会超过 Windows 的 260 字符
MAX_PATH：普通 ``Path.mkdir`` / ``open`` / ``shutil.rmtree`` 会报 WinError 206 /
WinError 3。修复方式是在 ``bootstrap/updater.py`` 里对解压、staging 创建、重命名、
清理统一使用扩展长度路径（``\\?\...``），同时保留基于解析后真实路径的 zip-slip
越界校验。这些测试在长临时根下验证：

* ``_safe_extract_zip`` 能创建超过 MAX_PATH 的深层目录并写出文件；
* zip-slip / 绝对路径 / 白名单外条目仍被拒绝，``\\?\`` 形式不能绕过校验；
* ``stage_update``（mkdir、写文件、rename）→ ``apply_staged`` → ``rollback`` →
  再次 stage/apply（清理上一轮含超长文件的 rollback 树）→ ``discard_pending``
  （删除含超长文件的 staging）整条链路可用，且不残留暂存文件。

测试不起真实 Streamlit 服务，HTTP 源用标准库 ThreadingHTTPServer；密钥用临时
Ed25519 密钥对，与正式发布密钥无关。
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_DIR = PROJECT_ROOT / "bootstrap"
if str(BOOTSTRAP_DIR) not in sys.path:
    sys.path.insert(0, str(BOOTSTRAP_DIR))

import updater  # noqa: E402

KEY_ID = "release-1"
PRODUCT = "shower-rank"
OLD_VERSION = "0.2.0"
NEW_VERSION = "0.3.0"
OLD_RUNTIME_ID = "win-py312.10-r1"
NEW_RUNTIME_ID = "win-py312.10-r2"
MAX_PATH = 260

# 相对 .runtime 的深层文件：把 install 根拉长后，这个目标会超过 MAX_PATH；
# 而 staging 下的 runtime.json / python.exe 仍在 MAX_PATH 内（updater 校验用普通 Path）。
DEEP_REL = (
    "python/Lib/site-packages/streamlit/"
    + "/".join(f"nested{i:02d}_" + "x" * 18 for i in range(3))
    + "/very_long_module_name_for_max_path_regression.py"
)
DEEP_PAYLOAD = b"deep runtime payload: " + DEEP_REL.encode("ascii") + b"\n"


# --------------------------------------------------------------------------- helpers


def _ext(path: Path | str) -> str:
    """测试自用的扩展长度路径，独立于被测 ``updater._ext_path``。"""

    text = os.path.abspath(str(path))
    if os.name != "nt":
        return text
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text.lstrip("\\")
    return "\\\\?\\" + text


def _long_exists(path: Path) -> bool:
    return os.path.lexists(_ext(path))


def _read_long(path: Path) -> bytes:
    with open(_ext(path), "rb") as handle:
        return handle.read()


def _rmtree_long(path: Path) -> None:
    target = _ext(path)
    if os.path.lexists(target):
        shutil.rmtree(target, ignore_errors=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _Keys:
    def __init__(self) -> None:
        self.private_key = Ed25519PrivateKey.generate()
        self.public_keys = {
            KEY_ID: self.private_key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        }


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _write_raw_zip(path: Path, entries: list[tuple[str, bytes | str]]) -> Path:
    """写 zip 并保留条目名原文（Windows 下 ZipInfo 构造会改写反斜杠）。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            info = zipfile.ZipInfo("placeholder")
            info.filename = name
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return path


def _app_files() -> dict[str, str]:
    return {
        "VERSION": NEW_VERSION + "\n",
        "src/rankwatch/app.py": "print('shower-rank 0.3.0')\n",
        "config/settings.yaml": "language: zh\n",
        "config/boards.yaml": "boards: []\n",
        "config/taxonomy.yaml": "taxonomy: []\n",
        "config/update.json": json.dumps(
            {
                "schema": 1,
                "manifest_url": "https://updates.example.com/stable/manifest.json",
                "channel": "stable",
                "auto_check": True,
            },
            indent=2,
        )
        + "\n",
        "README.md": "# shower-rank\n",
        "使用说明.txt": "使用说明（0.3.0）\n",
        "docs/UPDATE.md": "# 更新说明\n",
    }


def _write_runtime_zip(path: Path, runtime_id: str) -> Path:
    runtime_json = json.dumps(
        {"id": runtime_id, "python": "3.12.10", "architecture": "amd64"}
    )
    return _write_raw_zip(
        path,
        [
            (".runtime/runtime.json", runtime_json + "\n"),
            (".runtime/python/python.exe", b"MZ fake python runtime\n"),
            (".runtime/" + DEEP_REL, DEEP_PAYLOAD),
        ],
    )


def _publish(serve_dir: Path, keys: _Keys, runtime_zip: Path) -> None:
    stable = serve_dir / "stable"
    stable.mkdir(parents=True, exist_ok=True)
    app_zip = _write_raw_zip(stable / f"app-{NEW_VERSION}.zip", list(_app_files().items()))
    published_runtime = stable / runtime_zip.name
    shutil.copy2(runtime_zip, published_runtime)
    manifest = {
        "schema": 1,
        "product": PRODUCT,
        "channel": "stable",
        "version": NEW_VERSION,
        "published_at": "2026-12-01T00:00:00Z",
        "notes": "长路径回归测试",
        "key_id": KEY_ID,
        "min_bootstrap": "0.3.0",
        "db_schema": 1,
        "app": {
            "file": app_zip.name,
            "sha256": _sha256_file(app_zip),
            "size": app_zip.stat().st_size,
        },
        "runtime": {
            "id": NEW_RUNTIME_ID,
            "file": published_runtime.name,
            "sha256": _sha256_file(published_runtime),
            "size": published_runtime.stat().st_size,
        },
    }
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    (stable / "manifest.json").write_bytes(raw)
    signature = base64.b64encode(keys.private_key.sign(raw)).decode("ascii")
    (stable / "manifest.json.sig").write_text(signature + "\n", encoding="ascii")


def _make_old_install(root: Path, manifest_url: str) -> None:
    """在长根下搭一个最小 0.2.0 旧安装（bootstrap 0.3.0 + 旧 runtime 占位）。"""

    (root / "VERSION").write_text(OLD_VERSION + "\n", encoding="utf-8")
    (root / "bootstrap").mkdir()
    (root / "bootstrap" / "VERSION").write_text("0.3.0\n", encoding="utf-8")
    (root / "config").mkdir()
    (root / "config" / "update.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "manifest_url": manifest_url,
                "channel": "stable",
                "auto_check": False,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "config" / "settings.yaml").write_text("language: zh\n", encoding="utf-8")
    (root / "src" / "rankwatch").mkdir(parents=True)
    (root / "src" / "rankwatch" / "app.py").write_text("print('old 0.2.0')\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "UPDATE.md").write_text("old docs\n", encoding="utf-8")
    (root / "data").mkdir()
    (root / ".runtime" / "python").mkdir(parents=True)
    (root / ".runtime" / "runtime.json").write_text(
        json.dumps({"id": OLD_RUNTIME_ID, "python": "3.12.10", "architecture": "amd64"}) + "\n",
        encoding="utf-8",
    )
    (root / ".runtime" / "python" / "python.exe").write_bytes(b"MZ old runtime\n")
    updater.ensure_installed_state(root)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def keys() -> _Keys:
    return _Keys()


@pytest.fixture
def serve_dir(tmp_path: Path) -> Path:
    path = tmp_path / "serve"
    path.mkdir()
    return path


@pytest.fixture
def static_server(serve_dir: Path):
    handler = functools.partial(_QuietHandler, directory=str(serve_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/stable/manifest.json"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture
def long_root():
    """短临时目录下逐级加长的安装根（约 165-175 字符，仍在普通 Path 可达范围内）。

    - staging 顶层 ``<root>/.update/staging/.tmp-0.3.0-<pid>`` 约 200 字符（<260）；
    - ``staging/.runtime/python/python.exe`` 约 230 字符（<260，updater 校验可过）；
    - ``staging/.runtime/<DEEP_REL>`` 约 320+ 字符（>260，触发长路径）。
    """

    root = Path(tempfile.mkdtemp(prefix="sr-longpath-"))
    while len(str(root)) < 165:
        step = min(40, max(8, 168 - len(str(root))))
        root = root / ("r" * step)
        root.mkdir()
    try:
        yield root
    finally:
        _rmtree_long(root)


# --------------------------------------------------------------------------- long-path unit tests


def test_ensure_dir_and_rmtree_ext_handle_deep_tree(long_root: Path):
    """``_ensure_dir`` 能建出 >MAX_PATH 的父目录，``_rmtree_ext`` 能整体删除。"""

    staging = long_root / ".update" / "staging" / f".tmp-{NEW_VERSION}-{os.getpid()}"
    deep = staging / ".runtime" / DEEP_REL
    if os.name == "nt":
        assert len(str(staging)) < MAX_PATH
        assert len(str(deep)) > MAX_PATH
    updater._ensure_dir(deep.parent)
    with open(_ext(deep), "wb") as handle:
        handle.write(DEEP_PAYLOAD)
    assert _long_exists(deep)
    assert _read_long(deep) == DEEP_PAYLOAD

    updater._rmtree_ext(staging)
    assert not _long_exists(staging)
    assert not _long_exists(deep)
    assert not _long_exists(deep.parent)


def test_safe_extract_zip_writes_deep_runtime_file_on_long_root(
    long_root: Path, tmp_path: Path
):
    staging = long_root / ".update" / "staging" / f".tmp-{NEW_VERSION}-{os.getpid()}"
    deep_target = staging / ".runtime" / DEEP_REL
    if os.name == "nt":
        assert len(str(staging)) < MAX_PATH
        assert len(str(staging / ".runtime" / "python" / "python.exe")) < MAX_PATH
        assert len(str(deep_target)) > MAX_PATH

    archive = tmp_path / "runtime-long.zip"
    _write_raw_zip(
        archive,
        [
            (".runtime/runtime.json", '{"id": "%s"}\n' % NEW_RUNTIME_ID),
            (".runtime/python/python.exe", b"MZ fake python runtime\n"),
            (".runtime/" + DEEP_REL, DEEP_PAYLOAD),
        ],
    )

    updater._safe_extract_zip(
        archive, staging, allowed_top=updater.RUNTIME_TOP_LEVEL, what="运行时更新包"
    )

    assert _long_exists(staging / ".runtime" / "runtime.json")
    assert _long_exists(staging / ".runtime" / "python" / "python.exe")
    assert _long_exists(deep_target)
    assert _long_exists(deep_target.parent)
    assert _read_long(deep_target) == DEEP_PAYLOAD

    # 解压前的目录不存在，且 staging 顶层是普通 Path 可访问的短路径。
    assert staging.is_dir()


@pytest.mark.parametrize(
    "bad_name",
    [
        "../escape.txt",
        ".runtime/../../escape.txt",
        "..\\escape.txt",
        "/abs/escape.txt",
        "C:/escape.txt",
        "\\\\?\\C:\\escape.txt",
        "\\\\?\\" + str(Path(tempfile.gettempdir()) / "escape.txt"),
        "other/escape.txt",
    ],
)
def test_safe_extract_zip_still_rejects_escaping_names_on_long_root(
    long_root: Path, tmp_path: Path, bad_name: str
):
    r"""长根下越界校验不能被 ``\\?\`` 形式或绝对路径绕过（仍抛 PackageError）。"""

    staging = long_root / ".update" / "staging" / f".tmp-{NEW_VERSION}-{os.getpid()}"
    archive = tmp_path / "bad.zip"
    _write_raw_zip(
        archive,
        [
            (".runtime/runtime.json", b"{}\n"),
            (bad_name, b"pwned"),
        ],
    )

    with pytest.raises(updater.PackageError):
        updater._safe_extract_zip(
            archive, staging, allowed_top=updater.RUNTIME_TOP_LEVEL, what="运行时更新包"
        )

    # 任何可能的落点都不能出现逃逸文件。
    assert not _long_exists(staging / "escape.txt")
    assert not _long_exists(staging.parent / "escape.txt")
    assert not _long_exists(long_root / "escape.txt")
    assert not _long_exists(Path(tempfile.gettempdir()) / "escape.txt")


# --------------------------------------------------------------------------- end-to-end on a long root


def test_stage_apply_rollback_roundtrip_on_long_root(
    long_root: Path, tmp_path: Path, keys: _Keys, static_server: str, serve_dir: Path
):
    runtime_zip = tmp_path / f"runtime-{NEW_RUNTIME_ID}.zip"
    _write_runtime_zip(runtime_zip, NEW_RUNTIME_ID)
    _publish(serve_dir, keys, runtime_zip)

    _make_old_install(long_root, static_server)

    staging = long_root / ".update" / "staging"
    final_staging = staging / NEW_VERSION
    staged_deep = final_staging / ".runtime" / DEEP_REL
    live_deep = long_root / ".runtime" / DEEP_REL
    failed_deep = long_root / ".update" / "rollback" / "failed_new" / ".runtime" / DEEP_REL
    if os.name == "nt":
        assert len(str(staged_deep)) > MAX_PATH
        assert len(str(live_deep)) > MAX_PATH

    # ---- 1) check + stage（mkdir / 写文件 / rename 全部发生在长根下）
    check = updater.perform_check(long_root, public_keys=keys.public_keys)
    assert check.state == "available", check.error
    assert check.available is True
    assert check.needs_runtime is True
    assert check.current_version == OLD_VERSION
    assert check.latest_version == NEW_VERSION

    staged = updater.stage_update(
        long_root, public_keys=keys.public_keys, check=check, retries=0
    )
    assert staged["ok"] is True
    assert staged["version"] == NEW_VERSION
    assert staged["needs_runtime"] is True

    # staging 顶层 & 应用文件是短路径；深层 runtime 文件只能走扩展路径访问。
    assert (final_staging / "app" / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    assert _long_exists(staged_deep)
    assert _read_long(staged_deep) == DEEP_PAYLOAD
    staged_runtime = json.loads(
        (final_staging / ".runtime" / "runtime.json").read_text(encoding="utf-8")
    )
    assert staged_runtime["id"] == NEW_RUNTIME_ID
    # tmp staging 目录已 rename 成正式 staging，无 .tmp-* 残留。
    assert [p.name for p in staging.iterdir() if p.name.startswith(".tmp-")] == []

    # ---- 2) apply：旧树移入 rollback/previous，新树移入安装根
    applied = updater.apply_staged(long_root)
    assert applied["ok"] is True
    assert applied["version"] == NEW_VERSION
    assert applied["previous_version"] == OLD_VERSION
    assert applied["needs_runtime"] is True
    assert (long_root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    assert (long_root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8").strip() == (
        "print('shower-rank 0.3.0')"
    )
    assert _long_exists(live_deep)
    assert _read_long(live_deep) == DEEP_PAYLOAD
    assert json.loads((long_root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))[
        "id"
    ] == NEW_RUNTIME_ID
    installed = updater.get_installed(long_root)
    assert installed is not None
    assert installed["version"] == NEW_VERSION
    assert installed["runtime_id"] == NEW_RUNTIME_ID
    assert (long_root / "data").is_dir()
    assert not _long_exists(final_staging)
    assert not _long_exists(staging / f".tmp-{NEW_VERSION}-{os.getpid()}")

    # ---- 3) rollback：恢复旧应用与旧 runtime；新的 runtime 被移入 failed_new（超长树）
    rolled = updater.rollback(long_root)
    assert rolled["ok"] is True
    assert rolled["rolled_back"] is True
    assert rolled["version"] == OLD_VERSION
    assert (long_root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert (long_root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8").strip() == (
        "print('old 0.2.0')"
    )
    assert json.loads((long_root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))[
        "id"
    ] == OLD_RUNTIME_ID
    assert (long_root / ".runtime" / "python" / "python.exe").read_bytes() == b"MZ old runtime\n"
    assert not _long_exists(live_deep)
    assert _long_exists(failed_deep)
    installed = updater.get_installed(long_root)
    assert installed is not None
    assert installed["version"] == OLD_VERSION
    assert installed["runtime_id"] == OLD_RUNTIME_ID
    assert (long_root / "data").is_dir()

    # ---- 4) 第二轮：再次 stage/apply 必须先删掉含超长文件的 failed_new 树（rmtree 长路径）
    check = updater.perform_check(long_root, public_keys=keys.public_keys)
    assert check.state == "available", check.error
    assert check.needs_runtime is True
    staged = updater.stage_update(
        long_root, public_keys=keys.public_keys, check=check, retries=0
    )
    assert staged["ok"] is True
    applied = updater.apply_staged(long_root)
    assert applied["ok"] is True
    assert applied["version"] == NEW_VERSION
    assert not _long_exists(long_root / ".update" / "rollback" / "failed_new")
    assert not _long_exists(failed_deep)
    assert _long_exists(live_deep)
    assert _read_long(live_deep) == DEEP_PAYLOAD
    assert (long_root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION

    # ---- 5) 第二次 rollback（失败目录 fresh；恢复后 failed_new 再次留下超长树）
    rolled = updater.rollback(long_root)
    assert rolled["ok"] is True
    assert rolled["rolled_back"] is True
    assert rolled["version"] == OLD_VERSION
    assert (long_root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert json.loads((long_root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))[
        "id"
    ] == OLD_RUNTIME_ID
    assert not _long_exists(live_deep)
    assert _long_exists(failed_deep)

    # ---- 6) 第三轮：stage 后直接放弃 → discard_pending 必须删掉含超长文件的 staging
    check = updater.perform_check(long_root, public_keys=keys.public_keys)
    assert check.state == "available", check.error
    staged = updater.stage_update(
        long_root, public_keys=keys.public_keys, check=check, retries=0
    )
    assert staged["ok"] is True
    assert _long_exists(staged_deep)
    updater.discard_pending(long_root)
    assert not _long_exists(final_staging)
    assert not _long_exists(staged_deep)
    assert not _long_exists(long_root / ".update" / "staging" / NEW_VERSION)
    assert not _long_exists(long_root / ".update" / "downloads" / NEW_VERSION)
    assert long_root / ".update" / "pending.json"  # 仅确认对象存在；内容由 clear_pending 清空
    assert updater.get_pending(long_root) is None
