"""Signed, staged and rollback-safe updater for Shower Rank.

This module is deliberately independent from the ``rankwatch`` package so the
launcher can update application code while the old code is not importable or is
being replaced.  It uses only the standard library at import time
(``cryptography`` is imported lazily when a signature is verified).

Layout under the install root::

    VERSION, src/, config/, docs/, README.md, 使用说明.txt   managed app files
    bootstrap/                                            launcher + updater + keys
    .runtime/                                             portable Python (optional)
    data/                                                 user data (never replaced)
    .update/                                              state, staging, rollback

The stable update protocol is an HTTPS directory (loopback HTTP is accepted
for local tests) containing ``manifest.json``, ``manifest.json.sig`` and the
artifact zip files referenced by the manifest.  See docs/UPDATE.md.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

PRODUCT = "shower-rank"
MANIFEST_SCHEMA = 1
INSTALLED_SCHEMA = 1
STATE_SCHEMA = 1
PENDING_SCHEMA = 1
DEFAULT_CHANNEL = "stable"
DEFAULT_KEY_ID = "release-1"
DEFAULT_TIMEOUT = 5.0
ARTIFACT_TIMEOUT = 45.0
DOWNLOAD_CHUNK = 256 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_SIGNATURE_BYTES = 16 * 1024
MAX_ARCHIVE_FILES = 60_000
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024

APP_TOP_LEVEL = frozenset(
    {"VERSION", "src", "config", "docs", "README.md", "使用说明.txt"}
)
APP_REQUIRED = (
    "VERSION",
    "src/rankwatch/app.py",
    "config/settings.yaml",
    "config/boards.yaml",
    "config/taxonomy.yaml",
    "config/update.json",
    "README.md",
    "使用说明.txt",
    "docs",
)
RUNTIME_TOP_LEVEL = frozenset({".runtime"})
MANAGED_ENTRIES = (
    "VERSION",
    "src",
    "config",
    "docs",
    "README.md",
    "使用说明.txt",
)
CONFIG_BASENAMES = (
    "settings.yaml",
    "boards.yaml",
    "taxonomy.yaml",
    "update.json",
)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class UpdateError(RuntimeError):
    """Base class for all expected update failures."""


class ManifestError(UpdateError):
    """The manifest URL, payload or channel is invalid."""


class SignatureError(UpdateError):
    """The detached Ed25519 signature could not be trusted."""


class DownloadError(UpdateError):
    """A manifest or artifact could not be downloaded."""


class PackageError(UpdateError):
    """An artifact's bytes, archive structure or contents are unsafe/invalid."""


class ApplyError(UpdateError):
    """A staged update could not be applied or rolled back cleanly."""


class ApplyBlocked(ApplyError):
    """Applying is temporarily unsafe (a refresh worker is still running)."""


ProgressCallback = Callable[[float, str], None]


# --------------------------------------------------------------------------- helpers


def get_root() -> Path:
    """Return the install root (``RANKWATCH_HOME`` wins for tests/portable use)."""

    override = os.environ.get("RANKWATCH_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _data_dir(root: Path) -> Path:
    override = os.environ.get("RANKWATCH_DATA_DIR", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_absolute() else (root / p).resolve()
    return root / "data"


def _db_path(root: Path) -> Path:
    override = os.environ.get("RANKWATCH_DB", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_absolute() else (root / p).resolve()
    return _data_dir(root) / "rankwatch.db"


def _update_dir(root: Path) -> Path:
    return root / ".update"


def _ext_path(path: Path | str) -> str:
    """返回 Windows 扩展长度路径（``\\\\?\\`` 前缀），绕过 MAX_PATH=260 限制。

    只用于真正访问文件系统的调用（mkdir / open / replace / rmtree 等）。
    路径合法性与越界校验仍基于普通路径解析后的真实路径，绝不能把
    ``\\\\?\\`` 或 UNC 形式交给 ``_safe_parts`` / 白名单判定。
    非 Windows 平台原样返回绝对路径。
    """

    raw = os.fspath(path)
    if raw.startswith("\\\\?\\"):
        return raw
    text = os.path.abspath(raw)
    if os.name != "nt":
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _rmtree_ext(path: Path) -> None:
    """删除目录树（不存在则忽略）；用扩展长度路径兼容超过 MAX_PATH 的 runtime 树。"""

    target = _ext_path(path)
    if not os.path.lexists(target):
        return
    if os.path.isdir(target) and not os.path.islink(target):
        shutil.rmtree(target, ignore_errors=True)
        return
    try:
        os.unlink(target)
    except OSError:
        pass


def _ensure_dir(path: Path) -> Path:
    os.makedirs(_ext_path(path), exist_ok=True)
    return path


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path: Path, data: Any) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_version(value: str) -> tuple[int, int, int]:
    """Parse the strict stable SemVer subset used by update channels."""

    if not isinstance(value, str):
        raise UpdateError(f"版本号必须是字符串：{value!r}")
    match = _SEMVER_RE.match(value.strip())
    if not match:
        raise UpdateError(f"版本号格式必须为 X.Y.Z（仅稳定版）：{value!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def compare_versions(left: str, right: str) -> int:
    a, b = parse_version(left), parse_version(right)
    return (a > b) - (a < b)


def _require_int(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ManifestError(f"manifest 字段 {name} 非法：{value!r}")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"manifest 字段 {name} 必须是非空字符串")
    return value.strip()


def _validate_url(url: str, *, what: str = "URL") -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return url
    if (
        parsed.scheme == "http"
        and parsed.hostname in LOOPBACK_HOSTS
    ):
        return url
    raise ManifestError(
        f"{what} 必须使用 HTTPS（仅本机回环测试允许 HTTP）：{url!r}"
    )


def _validate_filename(value: Any, name: str) -> str:
    text = _require_str(value, name)
    if "/" in text or "\\" in text or ".." in text or not _SAFE_FILE_RE.match(text):
        raise ManifestError(f"manifest 字段 {name} 必须是纯文件名：{value!r}")
    return text


def _validate_sha(value: Any, name: str) -> str:
    text = _require_str(value, name).lower()
    if not _SHA256_RE.match(text):
        raise ManifestError(f"manifest 字段 {name} 必须是 64 位 SHA-256 十六进制")
    return text


# --------------------------------------------------------------------------- config / installed


def load_update_config(root: Path | None = None) -> dict[str, Any]:
    """Load config/update.json with an optional data/config override and env URL."""

    root = Path(root) if root is not None else get_root()
    base: dict[str, Any] = {
        "schema": 1,
        "manifest_url": "",
        "channel": DEFAULT_CHANNEL,
        "auto_check": True,
    }

    def _overlay(path: Path) -> None:
        data = _read_json(path)
        if isinstance(data, dict):
            for key in ("schema", "manifest_url", "channel", "auto_check"):
                if key in data:
                    base[key] = data[key]

    _overlay(root / "config" / "update.json")
    user_file = _data_dir(root) / "config" / "update.json"
    if user_file.is_file():
        _overlay(user_file)

    env_url = os.environ.get("RANKWATCH_UPDATE_URL", "").strip()
    if env_url:
        base["manifest_url"] = env_url
    if not isinstance(base.get("manifest_url"), str):
        base["manifest_url"] = ""
    base["manifest_url"] = base["manifest_url"].strip()
    if not isinstance(base.get("channel"), str) or not base["channel"].strip():
        base["channel"] = DEFAULT_CHANNEL
    base["channel"] = base["channel"].strip()
    if not isinstance(base.get("auto_check"), bool):
        base["auto_check"] = True
    return base


def read_local_version(root: Path | None = None) -> str:
    root = Path(root) if root is not None else get_root()
    path = root / "VERSION"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise UpdateError(f"无法读取程序版本文件：{path}") from exc
    parse_version(text)
    return text


def read_bootstrap_version(root: Path | None = None) -> str:
    root = Path(root) if root is not None else get_root()
    try:
        text = (root / "bootstrap" / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    try:
        parse_version(text)
    except UpdateError:
        return "0.0.0"
    return text


def read_runtime_id(root: Path | None = None) -> str | None:
    root = Path(root) if root is not None else get_root()
    data = _read_json(root / ".runtime" / "runtime.json")
    if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"].strip():
        return data["id"].strip()
    return None


def _config_files(root: Path) -> list[str]:
    config_dir = root / "config"
    if not config_dir.is_dir():
        return []
    names: set[str] = set()
    for path in config_dir.iterdir():
        if path.is_file() and path.suffix.lower() in {".yaml", ".yml", ".json"}:
            names.add(path.name)
    return [f"config/{name}" for name in sorted(names)]


def _config_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for rel in _config_files(root):
        path = root / rel
        try:
            result[rel] = _sha256_file(path)
        except OSError:
            continue
    return result


def get_installed(root: Path | None = None) -> dict[str, Any] | None:
    root = Path(root) if root is not None else get_root()
    data = _read_json(_update_dir(root) / "installed.json")
    return data if isinstance(data, dict) else None


def ensure_installed_state(root: Path | None = None) -> dict[str, Any]:
    """Read installed.json, bootstrapping it for a fresh full/lite install."""

    root = Path(root) if root is not None else get_root()
    path = _update_dir(root) / "installed.json"
    existing = get_installed(root)
    if existing and isinstance(existing.get("version"), str):
        changed = False
        if not isinstance(existing.get("config_hashes"), dict):
            existing["config_hashes"] = _config_hashes(root)
            changed = True
        if "bootstrap_version" not in existing:
            existing["bootstrap_version"] = read_bootstrap_version(root)
            changed = True
        if "runtime_id" not in existing:
            existing["runtime_id"] = read_runtime_id(root)
            changed = True
        if changed:
            _write_json(path, existing)
        return existing

    version = read_local_version(root)
    runtime_id = read_runtime_id(root)
    state = {
        "schema": INSTALLED_SCHEMA,
        "version": version,
        "bootstrap_version": read_bootstrap_version(root),
        "runtime_id": runtime_id,
        "db_schema": _db_user_version(_db_path(root)),
        "config_hashes": _config_hashes(root),
        "installed_at": now_iso(),
    }
    _write_json(path, state)
    return state


# --------------------------------------------------------------------------- worker guard


def _pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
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


def worker_alive(root: Path | None = None) -> bool:
    """Return True when the local refresh worker recorded in SQLite is alive."""

    root = Path(root) if root is not None else get_root()
    db_path = _db_path(root)
    if not db_path.is_file():
        return False
    try:
        con = sqlite3.connect(str(db_path), timeout=3)
        try:
            row = con.execute(
                "SELECT value FROM app_state WHERE key = 'worker_pid'"
            ).fetchone()
        finally:
            # ``with sqlite3.connect(...)`` only commits/rolls back; it does not
            # close the connection.  On Windows a stale connection would keep
            # -wal/-shm handles open and break rollback's sidecar cleanup.
            con.close()
    except sqlite3.Error:
        # Be conservative: if we cannot prove no worker is running, do not swap files.
        return True
    if not row or row[0] is None:
        return False
    try:
        pid = int(str(row[0]))
    except (TypeError, ValueError):
        return False
    return _pid_alive(pid)


def _db_user_version(db_path: Path) -> int:
    if not db_path.is_file():
        return 0
    try:
        con = sqlite3.connect(str(db_path), timeout=5)
        try:
            row = con.execute("PRAGMA user_version").fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise UpdateError(f"无法读取数据库版本：{db_path}（{exc}）") from exc
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError) as exc:
        raise UpdateError(f"数据库 user_version 非法：{row!r}") from exc


# --------------------------------------------------------------------------- manifest


@dataclass(frozen=True)
class Artifact:
    file: str
    sha256: str
    size: int


@dataclass(frozen=True)
class RuntimeSpec:
    id: str
    file: str | None = None
    sha256: str | None = None
    size: int | None = None


@dataclass(frozen=True)
class Manifest:
    schema: int
    product: str
    channel: str
    version: str
    published_at: str
    notes: str
    key_id: str
    min_bootstrap: str
    db_schema: int
    app: Artifact
    runtime: RuntimeSpec
    raw: dict[str, Any] = field(repr=False, compare=False, default_factory=dict)
    manifest_url: str = field(default="", compare=False)

    @property
    def app_url(self) -> str:
        return urllib.parse.urljoin(self.manifest_url, self.app.file)

    def runtime_url(self) -> str | None:
        if not self.runtime.file:
            return None
        return urllib.parse.urljoin(self.manifest_url, self.runtime.file)


def _artifact_from_dict(value: Any, name: str) -> Artifact:
    if not isinstance(value, dict):
        raise ManifestError(f"manifest 字段 {name} 必须是对象")
    return Artifact(
        file=_validate_filename(value.get("file"), f"{name}.file"),
        sha256=_validate_sha(value.get("sha256"), f"{name}.sha256"),
        size=_require_int(value.get("size"), f"{name}.size", minimum=0),
    )


def _runtime_from_dict(value: Any) -> RuntimeSpec:
    if not isinstance(value, dict):
        raise ManifestError("manifest 字段 runtime 必须是对象")
    runtime_id = _require_str(value.get("id"), "runtime.id")
    file_value = value.get("file")
    if file_value in (None, ""):
        return RuntimeSpec(id=runtime_id)
    return RuntimeSpec(
        id=runtime_id,
        file=_validate_filename(file_value, "runtime.file"),
        sha256=_validate_sha(value.get("sha256"), "runtime.sha256"),
        size=_require_int(value.get("size"), "runtime.size", minimum=0),
    )


def validate_manifest(data: Any, manifest_url: str) -> Manifest:
    if not isinstance(data, dict):
        raise ManifestError("manifest 顶层必须是 JSON 对象")
    schema = _require_int(data.get("schema"), "schema")
    if schema != MANIFEST_SCHEMA:
        raise ManifestError(f"不支持的 manifest schema：{schema}（需要 {MANIFEST_SCHEMA}）")
    product = _require_str(data.get("product"), "product")
    if product != PRODUCT:
        raise ManifestError(f"manifest product 不匹配：{product!r}")
    channel = _require_str(data.get("channel"), "channel")
    version = _require_str(data.get("version"), "version")
    min_bootstrap = _require_str(data.get("min_bootstrap"), "min_bootstrap")
    try:
        parse_version(version)
        parse_version(min_bootstrap)
    except UpdateError as exc:
        # A malformed version in the manifest is a manifest error, not a
        # generic updater failure; callers catch ManifestError specifically.
        raise ManifestError(str(exc)) from exc
    published_at = _require_str(data.get("published_at"), "published_at")
    notes_value = data.get("notes", "")
    if not isinstance(notes_value, str):
        raise ManifestError("manifest 字段 notes 必须是字符串")
    key_id = _require_str(data.get("key_id"), "key_id")
    db_schema = _require_int(data.get("db_schema"), "db_schema")
    app = _artifact_from_dict(data.get("app"), "app")
    if not app.file.lower().endswith(".zip"):
        raise ManifestError("app.file 必须是 .zip 文件")
    runtime = _runtime_from_dict(data.get("runtime"))
    if runtime.file and not runtime.file.lower().endswith(".zip"):
        raise ManifestError("runtime.file 必须是 .zip 文件")
    return Manifest(
        schema=schema,
        product=product,
        channel=channel,
        version=version,
        published_at=published_at,
        notes=notes_value,
        key_id=key_id,
        min_bootstrap=min_bootstrap,
        db_schema=db_schema,
        app=app,
        runtime=runtime,
        raw=data,
        manifest_url=manifest_url,
    )


# --------------------------------------------------------------------------- HTTP / crypto


def _http_get_bytes(url: str, *, timeout: float, max_bytes: int, what: str) -> bytes:
    _validate_url(url, what=what)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"ShowerRank-Updater/{read_bootstrap_version()}",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise DownloadError(f"{what} 返回 HTTP {status}")
            data = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise DownloadError(f"{what} 返回 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise DownloadError(f"{what} 下载失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise DownloadError(f"{what} 下载超时") from exc
    if len(data) > max_bytes:
        raise DownloadError(f"{what} 超过大小限制")
    return data


def load_public_keys(keys_dir: Path | None = None) -> dict[str, str]:
    keys_dir = keys_dir or (Path(__file__).resolve().parent / "keys")
    keys: dict[str, str] = {}
    if keys_dir.is_dir():
        for path in sorted(keys_dir.glob("*.pem")):
            try:
                keys[path.stem] = path.read_text(encoding="utf-8")
            except OSError:
                continue
    return keys


def _coerce_public_key(value: Any) -> Any:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if isinstance(value, Ed25519PublicKey):
        return value
    if isinstance(value, str):
        raw = value.encode("utf-8")
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        raise SignatureError("公钥格式不受支持")
    try:
        key = serialization.load_pem_public_key(raw)
    except Exception as exc:
        raise SignatureError(f"无法解析公钥：{exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise SignatureError("更新公钥必须为 Ed25519")
    return key


def verify_manifest_signature(
    manifest_bytes: bytes,
    signature_b64: str | bytes,
    *,
    key_id: str,
    public_keys: Mapping[str, Any] | None = None,
    keys_dir: Path | None = None,
) -> None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise SignatureError("缺少 cryptography 依赖，无法校验更新签名") from exc

    key_map = dict(public_keys) if public_keys is not None else load_public_keys(keys_dir)
    if key_id not in key_map:
        raise SignatureError(f"没有可用的更新公钥：{key_id}")
    key = _coerce_public_key(key_map[key_id])
    if not isinstance(key, Ed25519PublicKey):
        raise SignatureError("更新公钥必须为 Ed25519")
    try:
        raw_sig = base64.b64decode(
            signature_b64.strip() if isinstance(signature_b64, (str, bytes)) else b"",
            validate=True,
        )
    except Exception as exc:
        raise SignatureError("签名文件不是合法 Base64") from exc
    if len(raw_sig) != 64:
        raise SignatureError(f"签名长度非法：{len(raw_sig)} 字节（应为 64）")
    try:
        key.verify(raw_sig, manifest_bytes)
    except InvalidSignature as exc:
        raise SignatureError("更新清单签名校验失败") from exc


def fetch_manifest(
    manifest_url: str,
    *,
    public_keys: Mapping[str, Any] | None = None,
    keys_dir: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Manifest:
    """Download and verify a signed manifest; never accepts unsigned metadata."""

    _validate_url(manifest_url, what="manifest_url")
    manifest_bytes = _http_get_bytes(
        manifest_url, timeout=timeout, max_bytes=MAX_MANIFEST_BYTES, what="更新清单"
    )
    signature_text = _http_get_bytes(
        manifest_url + ".sig",
        timeout=timeout,
        max_bytes=MAX_SIGNATURE_BYTES,
        what="更新清单签名",
    ).decode("ascii", errors="strict")
    try:
        data = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"更新清单不是合法 JSON：{exc}") from exc
    # key_id is read before verification so a wrong key can be reported clearly.
    if not isinstance(data, dict) or not isinstance(data.get("key_id"), str):
        raise ManifestError("manifest 缺少 key_id")
    verify_manifest_signature(
        manifest_bytes,
        signature_text,
        key_id=data["key_id"],
        public_keys=public_keys,
        keys_dir=keys_dir,
    )
    return validate_manifest(data, manifest_url)


# --------------------------------------------------------------------------- state files


def _default_state(root: Path) -> dict[str, Any]:
    try:
        current = read_local_version(root)
    except UpdateError:
        current = str((get_installed(root) or {}).get("version") or "0.0.0")
    return {
        "schema": STATE_SCHEMA,
        "state": "unknown",
        "last_checked_at": None,
        "last_check_ok": False,
        "last_error": None,
        "current_version": current,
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


def get_state(root: Path | None = None) -> dict[str, Any]:
    root = Path(root) if root is not None else get_root()
    state = _default_state(root)
    stored = _read_json(_update_dir(root) / "state.json")
    if isinstance(stored, dict):
        for key, value in stored.items():
            if key == "download" and isinstance(value, dict):
                state["download"].update(value)
            elif key == "last_apply" and isinstance(value, dict):
                state["last_apply"].update(value)
            else:
                state[key] = value
    return state


def _merge_state(root: Path, updates: Mapping[str, Any]) -> dict[str, Any]:
    state = get_state(root)
    for key, value in updates.items():
        if key in ("download", "last_apply") and isinstance(value, dict):
            state[key].update(value)
        else:
            state[key] = value
    _ensure_dir(_update_dir(root))
    _write_json(_update_dir(root) / "state.json", state)
    return state


def get_pending(root: Path | None = None) -> dict[str, Any] | None:
    root = Path(root) if root is not None else get_root()
    data = _read_json(_update_dir(root) / "pending.json")
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        return None
    return data


def _write_pending(root: Path, pending: dict[str, Any]) -> None:
    _write_json(_update_dir(root) / "pending.json", pending)


def clear_pending(root: Path | None = None) -> None:
    root = Path(root) if root is not None else get_root()
    try:
        (_update_dir(root) / "pending.json").unlink(missing_ok=True)
    except OSError:
        pass


def discard_pending(root: Path | None = None) -> None:
    """Drop a staged update and its staging/download directories."""

    root = Path(root) if root is not None else get_root()
    pending = get_pending(root)
    clear_pending(root)
    if not pending:
        return
    version = pending.get("version")
    if isinstance(version, str) and _SEMVER_RE.match(version):
        # 暂存目录可能含超长 runtime 文件树（完整更新），必须用扩展长度路径删除。
        _rmtree_ext(_update_dir(root) / "staging" / version)
        _rmtree_ext(_update_dir(root) / "downloads" / version)


def write_restart_request(root: Path, target_version: str) -> Path:
    root = Path(root)
    path = _update_dir(root) / "restart.request"
    _write_json(path, {"requested_at": now_iso(), "version": target_version})
    return path


def read_restart_request(root: Path | None = None) -> dict[str, Any] | None:
    root = Path(root) if root is not None else get_root()
    data = _read_json(_update_dir(root) / "restart.request")
    return data if isinstance(data, dict) else None


def clear_restart_request(root: Path | None = None) -> None:
    root = Path(root) if root is not None else get_root()
    try:
        (_update_dir(root) / "restart.request").unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- check


@dataclass
class UpdateCheck:
    state: str
    current_version: str
    latest_version: str | None = None
    notes: str = ""
    published_at: str | None = None
    available: bool = False
    update_available: bool = False
    error: str | None = None
    app_size: int | None = None
    runtime_size: int | None = None
    needs_runtime: bool = False
    requires_full_package: bool = False
    channel: str = DEFAULT_CHANNEL
    manifest_url: str | None = None
    manifest: dict[str, Any] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "notes": self.notes,
            "published_at": self.published_at,
            "available": self.available,
            "update_available": self.update_available,
            "error": self.error,
            "app_size": self.app_size,
            "runtime_size": self.runtime_size,
            "needs_runtime": self.needs_runtime,
            "requires_full_package": self.requires_full_package,
            "channel": self.channel,
            "manifest_url": self.manifest_url,
        }


def _check_manifest(root: Path, manifest: Manifest) -> UpdateCheck:
    current = read_local_version(root)
    installed = get_installed(root) or {}
    bootstrap = read_bootstrap_version(root)
    installed_runtime = read_runtime_id(root)
    base = {
        "current_version": current,
        "latest_version": manifest.version,
        "notes": manifest.notes,
        "published_at": manifest.published_at,
        "app_size": manifest.app.size,
        "runtime_size": manifest.runtime.size,
        "channel": manifest.channel,
        "manifest_url": manifest.manifest_url,
    }
    if compare_versions(manifest.version, current) <= 0:
        return UpdateCheck(state="up_to_date", **base)

    db_current = _db_user_version(_db_path(root))
    if db_current > manifest.db_schema:
        raise UpdateError(
            f"当前数据库 schema 版本 {db_current} 高于更新包支持的 "
            f"{manifest.db_schema}，已拒绝自动更新（请安装更新的完整包或恢复旧备份）"
        )

    needs_runtime = (
        installed_runtime is not None and installed_runtime != manifest.runtime.id
    )
    requires_full = False
    if compare_versions(bootstrap, manifest.min_bootstrap) < 0:
        requires_full = True
    if needs_runtime and not manifest.runtime.file:
        requires_full = True

    if requires_full:
        return UpdateCheck(
            state="requires_full_package",
            update_available=True,
            available=False,
            needs_runtime=needs_runtime,
            requires_full_package=True,
            **base,
        )
    return UpdateCheck(
        state="available",
        update_available=True,
        available=True,
        needs_runtime=needs_runtime,
        requires_full_package=False,
        **base,
    )


def perform_check(
    root: Path | None = None,
    *,
    manifest_url: str | None = None,
    public_keys: Mapping[str, Any] | None = None,
    keys_dir: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    write_state: bool = True,
) -> UpdateCheck:
    """Check for an update; failures are returned as a state instead of raised.

    The result is also persisted to ``.update/state.json`` for the UI unless
    ``write_state=False``.
    """

    root = Path(root) if root is not None else get_root()
    try:
        ensure_installed_state(root)
    except UpdateError:
        pass
    config = load_update_config(root)
    channel = str(config.get("channel") or DEFAULT_CHANNEL)
    url = (manifest_url if manifest_url is not None else config.get("manifest_url", "")).strip()
    current = _default_state(root)["current_version"]
    timestamp = now_iso()
    check: UpdateCheck
    if not url:
        check = UpdateCheck(
            state="not_configured",
            current_version=current,
            channel=channel,
            manifest_url=None,
        )
    else:
        try:
            manifest = fetch_manifest(
                url,
                public_keys=public_keys,
                keys_dir=keys_dir,
                timeout=timeout,
            )
            if manifest.channel != channel:
                raise ManifestError(
                    f"更新源频道不匹配：manifest={manifest.channel!r}，"
                    f"本地配置={channel!r}"
                )
            check = _check_manifest(root, manifest)
            check.manifest = manifest.raw
        except UpdateError as exc:
            check = UpdateCheck(
                state="error",
                current_version=current,
                error=str(exc),
                channel=channel,
                manifest_url=url,
            )
        except Exception as exc:  # malformed remote data must never crash the UI
            check = UpdateCheck(
                state="error",
                current_version=current,
                error=f"检查更新失败：{exc}",
                channel=channel,
                manifest_url=url,
            )
    if write_state:
        _merge_state(
            root,
            {
                "state": check.state,
                "last_checked_at": timestamp,
                "last_check_ok": check.state not in {"error", "not_configured"},
                "last_error": check.error,
                "current_version": check.current_version,
                "latest_version": check.latest_version,
                "latest_notes": check.notes,
                "update_available": check.update_available,
                "app_size": check.app_size,
                "runtime_size": check.runtime_size,
                "needs_runtime": check.needs_runtime,
                "requires_full_package": check.requires_full_package,
            },
        )
    return check


# --------------------------------------------------------------------------- download / extract


def _download_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    timeout: float = ARTIFACT_TIMEOUT,
    progress: Callable[[int, int], None] | None = None,
    retries: int = 2,
) -> str:
    _validate_url(url, what="下载地址")
    _ensure_dir(dest.parent)
    part = dest.with_name(dest.name + ".part")
    last_error: Exception | None = None
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"ShowerRank-Updater/{read_bootstrap_version()}",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise DownloadError(f"下载返回 HTTP {status}")
                total = expected_size
                if total is None:
                    try:
                        total = int(response.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        total = 0
                digest = hashlib.sha256()
                received = 0
                with part.open("wb") as fh:
                    while True:
                        chunk = response.read(DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        received += len(chunk)
                        if expected_size is not None and received > expected_size:
                            raise PackageError(
                                f"下载内容超过清单声明大小（{received} > {expected_size}）"
                            )
                        digest.update(chunk)
                        fh.write(chunk)
                        if progress is not None:
                            progress(received, total or expected_size or received)
            if expected_size is not None and received != expected_size:
                raise PackageError(
                    f"下载大小不符：实际 {received}，清单 {expected_size}"
                )
            got_sha = digest.hexdigest()
            if expected_sha256 is not None and got_sha.lower() != expected_sha256.lower():
                raise PackageError(
                    f"SHA-256 校验失败：实际 {got_sha}，清单 {expected_sha256}"
                )
            os.replace(part, dest)
            return got_sha
        except PackageError:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except urllib.error.HTTPError as exc:
            last_error = DownloadError(f"下载返回 HTTP {exc.code}")
        except urllib.error.URLError as exc:
            last_error = DownloadError(f"下载失败：{exc.reason}")
        except (TimeoutError, OSError) as exc:
            last_error = DownloadError(f"下载失败：{exc}")
        except DownloadError as exc:
            last_error = exc
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        if attempt + 1 < attempts:
            time.sleep(0.5)
    raise last_error or DownloadError("下载失败")


def _safe_parts(name: str) -> list[str]:
    if not name or "\\" in name or "\x00" in name:
        raise PackageError(f"压缩包包含非法路径：{name!r}")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise PackageError(f"压缩包包含绝对路径：{name!r}")
    parts = PurePosixPath(name).parts
    if not parts:
        raise PackageError(f"压缩包包含空路径：{name!r}")
    for part in parts:
        if part in ("", ".", ".."):
            raise PackageError(f"压缩包包含路径穿越：{name!r}")
    return list(parts)


def _safe_extract_zip(
    zip_path: Path, dest: Path, *, allowed_top: frozenset[str], what: str
) -> None:
    if not zipfile.is_zipfile(zip_path):
        raise PackageError(f"{what} 不是合法 zip 文件")
    _ensure_dir(dest)
    dest_resolved = dest.resolve()
    total_bytes = 0
    count = 0
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            raw_name = info.filename
            if raw_name.endswith("/"):
                continue
            count += 1
            if count > MAX_ARCHIVE_FILES:
                raise PackageError(f"{what} 文件数量超过限制")
            parts = _safe_parts(raw_name)
            if parts[0] not in allowed_top:
                raise PackageError(f"{what} 包含白名单外路径：{raw_name!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise PackageError(f"{what} 不允许符号链接：{raw_name!r}")
            total_bytes += info.file_size
            if total_bytes > MAX_ARCHIVE_BYTES:
                raise PackageError(f"{what} 解压后体积超过限制")
            target = dest.joinpath(*parts)
            try:
                # 越界校验用普通路径解析后的真实路径（绝不能用 \\?\ 形式绕过判定）。
                target.resolve().relative_to(dest_resolved)
            except ValueError as exc:
                raise PackageError(f"{what} 路径越界：{raw_name!r}") from exc
            # 落盘走扩展长度路径：长安装根 + 深层 runtime 文件可能超过 MAX_PATH。
            _ensure_dir(target.parent)
            with archive.open(info, "r") as source, open(_ext_path(target), "wb") as out:
                shutil.copyfileobj(source, out, length=DOWNLOAD_CHUNK)


def _validate_app_tree(app_dir: Path, manifest: Manifest) -> None:
    if not app_dir.is_dir():
        raise PackageError("应用包解压目录缺失")
    for relative in APP_REQUIRED:
        if not (app_dir / relative).exists():
            raise PackageError(f"应用包缺少必需内容：{relative}")
    docs_dir = app_dir / "docs"
    if not docs_dir.is_dir() or not any(docs_dir.iterdir()):
        raise PackageError("应用包缺少 docs 文档目录")
    try:
        embedded_version = (app_dir / "VERSION").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PackageError(f"应用包 VERSION 不可读：{exc}") from exc
    if embedded_version != manifest.version:
        raise PackageError(
            f"应用包 VERSION（{embedded_version}）与清单版本（{manifest.version}）不一致"
        )


def _validate_runtime_tree(runtime_dir: Path, runtime_spec: RuntimeSpec) -> None:
    runtime_json = runtime_dir / "runtime.json"
    exe_win = runtime_dir / "python" / "python.exe"
    if not exe_win.is_file():
        raise PackageError("运行时包缺少 .runtime/python/python.exe")
    data = _read_json(runtime_json)
    if not isinstance(data, dict) or data.get("id") != runtime_spec.id:
        raise PackageError(
            f"运行时包 runtime.json id 与清单不一致（期望 {runtime_spec.id!r}）"
        )


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


# --------------------------------------------------------------------------- stage


def stage_update(
    root: Path | None = None,
    *,
    manifest_url: str | None = None,
    public_keys: Mapping[str, Any] | None = None,
    keys_dir: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    check: UpdateCheck | None = None,
    progress_cb: ProgressCallback | None = None,
    retries: int = 2,
) -> dict[str, Any]:
    """Download, verify and unpack an available update into ``.update/staging``."""

    root = Path(root) if root is not None else get_root()
    if check is None:
        check = perform_check(
            root,
            manifest_url=manifest_url,
            public_keys=public_keys,
            keys_dir=keys_dir,
            timeout=timeout,
        )
    if check.state == "up_to_date":
        return {"ok": True, "up_to_date": True, "version": check.current_version}
    if check.state == "requires_full_package":
        raise UpdateError("当前更新需要下载完整安装包（运行时或启动器不兼容）")
    if check.state != "available" or not check.available:
        raise UpdateError(check.error or "当前没有可下载的更新")
    if check.manifest is None or not check.manifest_url:
        raise UpdateError("更新清单上下文缺失，请重新检查更新")

    manifest = validate_manifest(check.manifest, check.manifest_url)
    target = manifest.version
    updir = _update_dir(root)
    staging_root = updir / "staging"
    final_staging = staging_root / target
    downloads = updir / "downloads" / target

    existing = get_pending(root)
    if (
        existing
        and existing.get("version") == target
        and (final_staging / "app").is_dir()
        and (not existing.get("needs_runtime") or (final_staging / ".runtime").is_dir())
    ):
        _merge_state(
            root,
            {
                "download": {
                    "status": "done",
                    "percent": 100,
                    "message": "更新已下载完成",
                    "error": None,
                }
            },
        )
        return {
            "ok": True,
            "version": target,
            "needs_runtime": bool(existing.get("needs_runtime")),
            "already_staged": True,
        }

    _ensure_dir(staging_root)
    tmp_staging = staging_root / f".tmp-{target}-{os.getpid()}"
    _rmtree_ext(tmp_staging)
    _ensure_dir(tmp_staging)
    total_bytes = manifest.app.size + (
        manifest.runtime.size or 0 if check.needs_runtime else 0
    )
    completed_bytes = 0
    last_write = [0.0]

    def _emit(percent: float, message: str) -> None:
        if progress_cb is not None:
            progress_cb(percent, message)

    def _set_progress(percent: float, message: str, *, force: bool = False) -> None:
        # Limit state-file writes while still giving smooth UI feedback.
        now = time.monotonic()
        if not force and now - last_write[0] < 0.15:
            return
        last_write[0] = now
        _merge_state(
            root,
            {
                "download": {
                    "status": "downloading",
                    "percent": max(0, min(100, int(percent))),
                    "message": message,
                    "error": None,
                }
            },
        )
        _emit(float(percent), message)

    _merge_state(
        root,
        {
            "download": {
                "status": "downloading",
                "percent": 0,
                "message": "正在准备下载…",
                "error": None,
            }
        },
    )
    _emit(0.0, "正在准备下载…")
    try:
        app_zip = downloads / manifest.app.file
        _set_progress(1.0, "正在下载应用更新…", force=True)

        def app_progress(received: int, total: int) -> None:
            nonlocal completed_bytes
            base = completed_bytes
            percent = 1.0 + 94.0 * ((base + received) / max(1, total_bytes))
            _set_progress(percent, f"正在下载应用更新（{received}/{total or '?'} 字节）…")

        _download_file(
            manifest.app_url,
            app_zip,
            expected_sha256=manifest.app.sha256,
            expected_size=manifest.app.size,
            timeout=ARTIFACT_TIMEOUT,
            progress=app_progress,
            retries=retries,
        )
        completed_bytes += manifest.app.size
        _set_progress(96.0, "正在解压并校验应用包…", force=True)
        app_dir = tmp_staging / "app"
        _safe_extract_zip(
            app_zip, app_dir, allowed_top=APP_TOP_LEVEL, what="应用更新包"
        )
        _validate_app_tree(app_dir, manifest)

        needs_runtime = bool(check.needs_runtime)
        if needs_runtime:
            runtime_file = manifest.runtime.file
            if not runtime_file or manifest.runtime.sha256 is None or manifest.runtime.size is None:
                raise PackageError("清单未提供运行时包")
            runtime_zip = downloads / runtime_file

            def runtime_progress(received: int, total: int) -> None:
                nonlocal completed_bytes
                base = completed_bytes
                percent = 1.0 + 94.0 * ((base + received) / max(1, total_bytes))
                _set_progress(
                    percent, f"正在下载新的运行环境（{received}/{total or '?'} 字节）…"
                )

            _set_progress(2.0, "正在下载新的运行环境…", force=True)
            _download_file(
                manifest.runtime_url() or "",
                runtime_zip,
                expected_sha256=manifest.runtime.sha256,
                expected_size=manifest.runtime.size,
                timeout=ARTIFACT_TIMEOUT,
                progress=runtime_progress,
                retries=retries,
            )
            completed_bytes += manifest.runtime.size
            _set_progress(96.0, "正在解压并校验运行环境…", force=True)
            _safe_extract_zip(
                runtime_zip,
                tmp_staging,
                allowed_top=RUNTIME_TOP_LEVEL,
                what="运行时更新包",
            )
            _validate_runtime_tree(tmp_staging / ".runtime", manifest.runtime)
        else:
            # Remove any runtime extracted by an unusual zip; app archives cannot contain it.
            _rmtree_ext(tmp_staging / ".runtime")

        # Swap the fully validated staging tree into place.
        if final_staging.exists():
            _rmtree_ext(final_staging)
        os.replace(_ext_path(tmp_staging), _ext_path(final_staging))
        pending = {
            "schema": PENDING_SCHEMA,
            "version": target,
            "manifest": manifest.raw,
            "manifest_url": manifest.manifest_url,
            "staging_dir": f".update/staging/{target}",
            "app_dir": "app",
            "runtime_dir": ".runtime" if needs_runtime else None,
            "needs_runtime": needs_runtime,
            "staged_at": now_iso(),
        }
        _write_pending(root, pending)
        _merge_state(
            root,
            {
                "download": {
                    "status": "done",
                    "percent": 100,
                    "message": "更新已下载完成，等待重启安装",
                    "error": None,
                }
            },
        )
        _emit(100.0, "更新已下载完成")
        return {
            "ok": True,
            "version": target,
            "needs_runtime": needs_runtime,
            "staged_at": pending["staged_at"],
        }
    except Exception as exc:
        _rmtree_ext(tmp_staging)
        message = str(exc)
        _merge_state(
            root,
            {
                "download": {
                    "status": "error",
                    "percent": 0,
                    "message": "下载或校验失败",
                    "error": message,
                }
            },
        )
        _emit(0.0, message)
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError(f"下载或暂存更新失败：{exc}") from exc


# --------------------------------------------------------------------------- apply / rollback


def _migrate_modified_config(
    root: Path, installed: Mapping[str, Any]
) -> list[str]:
    """Preserve configs the user customized before replacing config/."""

    old_hashes = installed.get("config_hashes")
    if not isinstance(old_hashes, dict):
        return []
    data_dir = _data_dir(root)
    user_config = _ensure_dir(data_dir / "config")
    migrated: list[str] = []
    for rel, old_hash in old_hashes.items():
        if not isinstance(rel, str) or not rel.startswith("config/"):
            continue
        name = rel.split("/", 1)[1]
        if "/" in name or "\\" in name or name in ("", ".", ".."):
            continue
        current = root / rel
        if not current.is_file():
            continue
        try:
            current_hash = _sha256_file(current)
        except OSError:
            continue
        if current_hash == str(old_hash):
            continue
        target = user_config / name
        if target.is_file():
            try:
                if _sha256_file(target) == current_hash:
                    migrated.append(f"config/{name}")
                    continue
            except OSError:
                pass
            backup_dir = _ensure_dir(user_config / ".backup")
            backup = backup_dir / f"{name}.{_stamp()}"
            try:
                shutil.copy2(target, backup)
            except OSError:
                pass
        try:
            shutil.copy2(current, target)
            migrated.append(f"config/{name}")
        except OSError:
            continue
    return migrated


def _backup_database(root: Path, old_version: str, new_version: str) -> Path | None:
    db_path = _db_path(root)
    if not db_path.is_file():
        return None
    backup_dir = _ensure_dir(_data_dir(root) / "backups")
    target = backup_dir / f"pre-update-{old_version}-to-{new_version}-{_stamp()}.db"
    src = sqlite3.connect(str(db_path), timeout=10)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        raise ApplyError(f"更新前数据库备份失败：{exc}") from exc
    finally:
        src.close()
    return target


def _restore_database_backup(root: Path, backup: Path) -> None:
    db_path = _db_path(root)
    _ensure_dir(db_path.parent)
    for suffix in ("-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        for attempt in range(6):
            try:
                candidate.unlink(missing_ok=True)
                break
            except OSError:
                # Windows may hold the sidecar briefly after SQLite closes it.
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    shutil.copy2(backup, db_path)


def _remove_path(path: Path) -> None:
    _rmtree_ext(path)


def apply_staged(
    root: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Swap a staged update into the install root, with rollback on any failure."""

    root = Path(root) if root is not None else get_root()
    pending = get_pending(root)
    if not pending:
        raise ApplyError("没有待安装的更新")
    if worker_alive(root) and not force:
        raise ApplyBlocked("刷新任务正在运行，请等待本轮结束后再重启安装更新")

    target = str(pending.get("version") or "")
    parse_version(target)
    manifest = validate_manifest(pending.get("manifest"), str(pending.get("manifest_url") or ""))
    if manifest.version != target:
        raise ApplyError("待安装清单与版本不一致")
    staging = root / str(pending.get("staging_dir") or "")
    app_dir = staging / str(pending.get("app_dir") or "app")
    needs_runtime = bool(pending.get("needs_runtime"))
    runtime_stage = staging / str(pending.get("runtime_dir") or ".runtime")
    if not app_dir.is_dir():
        raise ApplyError("暂存的应用目录已丢失，请重新下载更新")
    if needs_runtime and not runtime_stage.is_dir():
        raise ApplyError("暂存的运行环境目录已丢失，请重新下载更新")
    _validate_app_tree(app_dir, manifest)
    if needs_runtime:
        _validate_runtime_tree(runtime_stage, manifest.runtime)

    installed = ensure_installed_state(root)
    old_version = str(installed.get("version") or read_local_version(root))
    current = read_local_version(root)
    if compare_versions(target, current) <= 0:
        raise ApplyError(f"待安装版本 {target} 不高于当前版本 {current}")

    db_path = _db_path(root)
    db_current = _db_user_version(db_path)
    if db_current > manifest.db_schema:
        raise ApplyError(
            f"数据库 schema 版本 {db_current} 高于更新包支持的 {manifest.db_schema}"
        )
    db_size = db_path.stat().st_size if db_path.is_file() else 0
    free = shutil.disk_usage(str(root)).free
    if free < db_size + 8 * 1024 * 1024:
        raise ApplyError("磁盘可用空间不足，无法安全备份数据并安装更新")

    updir = _update_dir(root)
    rollback_root = updir / "rollback"
    previous_dir = rollback_root / "previous"

    # Preserve customized configs before config/ is replaced.
    migrated_config = _migrate_modified_config(root, installed)

    db_backup: Path | None = None
    if db_current < manifest.db_schema and db_path.is_file():
        db_backup = _backup_database(root, old_version, target)

    # Prepare rollback area and metadata before touching the live tree.
    old_runtime_exists = (root / ".runtime").exists()
    runtime_moved = needs_runtime and old_runtime_exists
    _rmtree_ext(rollback_root)
    _ensure_dir(previous_dir)
    meta = {
        "schema": 1,
        "old_version": old_version,
        "new_version": target,
        "started_at": now_iso(),
        "old_installed": installed,
        "db_backup": str(db_backup) if db_backup else None,
        "runtime_moved": runtime_moved,
        "migrated_config": migrated_config,
    }
    _write_json(rollback_root / "meta.json", meta)

    moved_old: list[str] = []
    moved_new: list[str] = []
    try:
        for entry in MANAGED_ENTRIES:
            live = root / entry
            if live.exists() or live.is_symlink():
                os.replace(live, previous_dir / entry)
                moved_old.append(entry)
        if runtime_moved:
            os.replace(root / ".runtime", previous_dir / ".runtime")
            moved_old.append(".runtime")

        for entry in MANAGED_ENTRIES:
            staged_entry = app_dir / entry
            if staged_entry.exists():
                os.replace(staged_entry, root / entry)
                moved_new.append(entry)
        if needs_runtime:
            os.replace(runtime_stage, root / ".runtime")
        else:
            # Without a runtime update, keep the existing .runtime untouched.
            pass

        old_runtime_id = installed.get("runtime_id")
        new_runtime_id = (
            manifest.runtime.id
            if (needs_runtime or old_runtime_id is not None)
            else None
        )
        new_installed = {
            "schema": INSTALLED_SCHEMA,
            "version": target,
            "bootstrap_version": installed.get("bootstrap_version")
            or read_bootstrap_version(root),
            "runtime_id": new_runtime_id,
            "db_schema": manifest.db_schema,
            "config_hashes": _config_hashes(root),
            "installed_at": now_iso(),
            "previous_version": old_version,
        }
        _write_json(updir / "installed.json", new_installed)
    except Exception as exc:
        # Roll back whatever was already moved; keep the original error visible.
        try:
            _restore_previous(root, reason=f"应用更新失败：{exc}")
        except Exception as rollback_exc:
            raise ApplyError(
                f"应用更新失败（{exc}），且自动回滚失败（{rollback_exc}）；"
                "请用完整安装包恢复"
            ) from exc
        raise ApplyError(f"应用更新失败，已自动回滚：{exc}") from exc

    clear_pending(root)
    _rmtree_ext(staging)
    _rmtree_ext(updir / "downloads" / target)
    timestamp = now_iso()
    _merge_state(
        root,
        {
            "state": "up_to_date",
            "current_version": target,
            "latest_version": target,
            "update_available": False,
            "last_error": None,
            "download": {
                "status": "idle",
                "percent": 0,
                "message": "",
                "error": None,
            },
            "last_apply": {
                "ok": True,
                "rolled_back": False,
                "version": target,
                "error": None,
                "at": timestamp,
            },
        },
    )
    return {
        "ok": True,
        "version": target,
        "previous_version": old_version,
        "needs_runtime": needs_runtime,
        "migrated_config": migrated_config,
        "db_backup": str(db_backup) if db_backup else None,
        "rollback_available": True,
    }


def _restore_previous(root: Path, *, reason: str | None = None) -> dict[str, Any]:
    """Internal rollback used both by public rollback() and in-process recovery."""

    updir = _update_dir(root)
    rollback_root = updir / "rollback"
    previous_dir = rollback_root / "previous"
    meta = _read_json(rollback_root / "meta.json")
    if not isinstance(meta, dict) or not isinstance(meta.get("old_installed"), dict):
        raise ApplyError("没有可用的回滚快照")
    old_installed = meta["old_installed"]
    old_version = str(meta.get("old_version") or old_installed.get("version") or "")
    new_version = str(meta.get("new_version") or "")
    failed_dir = rollback_root / "failed_new"
    _rmtree_ext(failed_dir)
    _ensure_dir(failed_dir)

    # Move the failed new tree aside, then restore the previous tree.
    for entry in MANAGED_ENTRIES:
        live = root / entry
        if live.exists() or live.is_symlink():
            try:
                os.replace(live, failed_dir / entry)
            except OSError:
                _remove_path(live)
    if bool(meta.get("runtime_moved")) and (root / ".runtime").exists():
        try:
            os.replace(root / ".runtime", failed_dir / ".runtime")
        except OSError:
            _remove_path(root / ".runtime")
    for entry in MANAGED_ENTRIES:
        saved = previous_dir / entry
        if saved.exists():
            os.replace(saved, root / entry)
    if bool(meta.get("runtime_moved")) and (previous_dir / ".runtime").exists():
        os.replace(previous_dir / ".runtime", root / ".runtime")

    db_backup_raw = meta.get("db_backup")
    if isinstance(db_backup_raw, str) and db_backup_raw:
        backup_path = Path(db_backup_raw)
        if backup_path.is_file():
            _restore_database_backup(root, backup_path)
    _write_json(updir / "installed.json", old_installed)
    clear_pending(root)
    timestamp = now_iso()
    _merge_state(
        root,
        {
            "state": "rolled_back",
            "current_version": old_version,
            "update_available": False,
            "last_error": None,
            "download": {
                "status": "idle",
                "percent": 0,
                "message": "",
                "error": None,
            },
            "last_apply": {
                "ok": False,
                "rolled_back": True,
                "version": new_version or None,
                "to_version": old_version,
                "error": reason,
                "at": timestamp,
            },
        },
    )
    return {"ok": True, "rolled_back": True, "version": old_version, "from_version": new_version}


def rollback(root: Path | None = None, *, reason: str | None = None) -> dict[str, Any]:
    """Restore the previous application/runtime/database snapshot."""

    root = Path(root) if root is not None else get_root()
    if worker_alive(root):
        raise ApplyBlocked("刷新任务正在运行，暂不能回滚；请先等刷新结束")
    return _restore_previous(root, reason=reason)


def apply_update(
    root: Path | None = None,
    *,
    manifest_url: str | None = None,
    public_keys: Mapping[str, Any] | None = None,
    keys_dir: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Convenience helper: check, stage and apply in one call (used by tests/CLI)."""

    root = Path(root) if root is not None else get_root()
    check = perform_check(
        root,
        manifest_url=manifest_url,
        public_keys=public_keys,
        keys_dir=keys_dir,
        timeout=timeout,
    )
    result = stage_update(
        root,
        manifest_url=manifest_url,
        public_keys=public_keys,
        keys_dir=keys_dir,
        timeout=timeout,
        check=check,
        progress_cb=progress_cb,
    )
    if result.get("up_to_date"):
        return result
    applied = apply_staged(root)
    applied["staged"] = True
    return applied
