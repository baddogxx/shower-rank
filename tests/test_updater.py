"""Offline tests for the signed, staged and rollback-safe updater (bootstrap/updater.py).

Everything here is self-contained and deterministic:

* Ed25519 key pairs are generated per test (never the repository's release key).
* Update sources are served by a throw-away ``http.server`` bound to 127.0.0.1:0.
* Install roots live under ``tmp_path``; the project root ``.update/`` is never touched.
* No external network access is performed.

CLI tests (subprocess) are at the bottom of this file so the documented command
``pytest tests/test_updater.py tests/test_launcher.py`` exercises them too.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import http.server
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import zipfile
from functools import partial
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP_DIR = PROJECT_ROOT / "bootstrap"
if str(BOOTSTRAP_DIR) not in sys.path:
    sys.path.insert(0, str(BOOTSTRAP_DIR))

import updater  # noqa: E402

CLI_PATH = BOOTSTRAP_DIR / "updater_cli.py"
KEY_ID = "release-1"
OLD_VERSION = "0.2.0"
NEW_VERSION = "0.3.0"
RUNTIME_OLD = "win-py312.10-r1"
RUNTIME_NEW = "win-py312.10-r2"
_MISSING = object()

_UPDATE_ENV_VARS = (
    "RANKWATCH_HOME",
    "RANKWATCH_DATA_DIR",
    "RANKWATCH_DB",
    "RANKWATCH_UPDATE_URL",
    "RANKWATCH_LAUNCHED_BY",
    "RANKWATCH_PORT",
)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def _clean_update_env(monkeypatch):
    """Make sure ambient RANKWATCH_* variables never leak between tests."""

    for name in _UPDATE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


class Keys:
    def __init__(self, key_id: str = KEY_ID):
        self.key_id = key_id
        self.private_key = Ed25519PrivateKey.generate()
        self.public_pem = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("ascii")
        self.public_keys = {key_id: self.public_pem}


@pytest.fixture
def keys() -> Keys:
    return Keys()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


@pytest.fixture
def static_server(tmp_path):
    """Factory: serve a directory over loopback HTTP on a random port."""

    started: list[tuple[http.server.ThreadingHTTPServer, threading.Thread]] = []

    def start(directory: Path) -> str:
        directory.mkdir(parents=True, exist_ok=True)
        handler = partial(_QuietHandler, directory=str(directory))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        started.append((httpd, thread))
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    yield start
    for httpd, thread in started:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture
def serve_dir(tmp_path) -> Path:
    return tmp_path / "serve"


# --------------------------------------------------------------------------- artifact helpers


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_raw_zip(path: Path, entries: list[tuple[str, bytes]]) -> Path:
    """Write a zip preserving the exact entry names (for traversal tests)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries:
            # ZipInfo.__init__ normalizes os.sep to "/" on Windows; assign after
            # construction so backslash names are stored verbatim.
            info = zipfile.ZipInfo("placeholder")
            info.filename = name
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, content)
    return path


def new_app_files(version: str = NEW_VERSION) -> dict[str, str]:
    return {
        "VERSION": f"{version}\n",
        "src/rankwatch/__init__.py": f'__version__ = "{version}"\n',
        "src/rankwatch/app.py": f"# new app {version}\nNEW_APP = True\n",
        "config/settings.yaml": f"app: shower-rank\nversion: {version}\nnew_setting: true\n",
        "config/boards.yaml": "boards:\n  - id: new-board\n",
        "config/taxonomy.yaml": "version: '1'\nnote: new-taxonomy\n",
        "config/update.json": json.dumps(
            {"schema": 1, "manifest_url": "", "channel": "stable", "auto_check": True},
            indent=2,
        )
        + "\n",
        "README.md": f"# Shower Rank {version}\n",
        "使用说明.txt": f"Shower Rank {version} 使用说明\n",
        "docs/x.md": f"# docs {version}\n",
        "docs/UPDATE.md": "# update docs\n",
    }


def make_app_zip(
    path: Path,
    version: str = NEW_VERSION,
    *,
    overrides: dict[str, str | bytes | None] | None = None,
    remove: tuple[str, ...] = (),
    extra_entries: list[tuple[str, bytes]] = (),
) -> Path:
    files: dict[str, str | bytes] = dict(new_app_files(version))
    for name in remove:
        files.pop(name, None)
    for name, value in (overrides or {}).items():
        if value is None:
            files.pop(name, None)
        else:
            files[name] = value
    entries = [
        (name, value.encode("utf-8") if isinstance(value, str) else value)
        for name, value in files.items()
    ]
    entries.extend(extra_entries)
    return write_raw_zip(path, entries)


def make_runtime_zip(
    path: Path,
    runtime_id: str = RUNTIME_OLD,
    *,
    include_exe: bool = True,
) -> Path:
    entries: list[tuple[str, bytes]] = [
        (
            ".runtime/runtime.json",
            (json.dumps({"id": runtime_id, "python": "3.12.10", "architecture": "amd64"}) + "\n").encode(
                "utf-8"
            ),
        ),
        (".runtime/Lib/site-packages/cryptography/keep.txt", b"fake package marker\n"),
    ]
    if include_exe:
        entries.insert(1, (".runtime/python/python.exe", b"MZ fake runtime python\n"))
    return write_raw_zip(path, entries)


def app_manifest(
    app_path: Path,
    version: str = NEW_VERSION,
    *,
    runtime_path: Path | None = None,
    runtime_id: str = RUNTIME_OLD,
) -> dict:
    manifest = {
        "schema": 1,
        "product": "shower-rank",
        "channel": "stable",
        "version": version,
        "published_at": "2026-12-01T00:00:00Z",
        "notes": f"Shower Rank {version} 更新说明",
        "key_id": KEY_ID,
        "min_bootstrap": "0.3.0",
        "db_schema": 1,
        "app": {
            "file": app_path.name,
            "sha256": sha256_file(app_path),
            "size": app_path.stat().st_size,
        },
        "runtime": {"id": runtime_id},
    }
    if runtime_path is not None:
        manifest["runtime"].update(
            {
                "file": runtime_path.name,
                "sha256": sha256_file(runtime_path),
                "size": runtime_path.stat().st_size,
            }
        )
    return manifest


def sign_manifest(raw: bytes, private_key: Ed25519PrivateKey) -> str:
    return base64.b64encode(private_key.sign(raw)).decode("ascii")


def publish_manifest(directory: Path, manifest: dict, private_key: Ed25519PrivateKey) -> bytes:
    directory.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    (directory / "manifest.json").write_bytes(raw)
    (directory / "manifest.json.sig").write_text(
        sign_manifest(raw, private_key) + "\n", encoding="ascii"
    )
    return raw


def build_release(
    directory: Path,
    keys: Keys,
    *,
    version: str = NEW_VERSION,
    runtime: bool = False,
    runtime_id: str = RUNTIME_OLD,
    app_overrides: dict[str, str | bytes | None] | None = None,
    extra_entries: list[tuple[str, bytes]] = (),
    app_path: Path | None = None,
    runtime_path: Path | None = None,
    manifest_mutator=None,
    signer: Ed25519PrivateKey | None = None,
    publish: bool = True,
) -> dict:
    """Create app/runtime zips and a signed manifest inside ``directory``."""

    directory.mkdir(parents=True, exist_ok=True)
    if app_path is None:
        app_path = make_app_zip(
            directory / f"app-{version}.zip",
            version,
            overrides=app_overrides,
            extra_entries=extra_entries,
        )
    if runtime_path is None and runtime:
        runtime_path = make_runtime_zip(directory / f"runtime-{runtime_id}.zip", runtime_id)
    manifest = app_manifest(
        app_path, version, runtime_path=runtime_path, runtime_id=runtime_id
    )
    if manifest_mutator is not None:
        manifest_mutator(manifest)
    if publish:
        publish_manifest(directory, manifest, signer or keys.private_key)
    return {
        "manifest": manifest,
        "app": app_path,
        "runtime": runtime_path,
        "manifest_url": None,  # filled by caller/server
    }


# --------------------------------------------------------------------------- install-root helpers


def make_check_root(
    root: Path,
    *,
    version: str = OLD_VERSION,
    bootstrap_version: str = "0.3.0",
    manifest_url: str = "",
    channel: str = "stable",
    auto_check: bool = True,
    runtime_id: str | None = None,
    with_config: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(version + "\n", encoding="utf-8")
    (root / "bootstrap").mkdir(exist_ok=True)
    (root / "bootstrap" / "VERSION").write_text(bootstrap_version + "\n", encoding="utf-8")
    if with_config:
        (root / "config").mkdir(exist_ok=True)
        (root / "config" / "update.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "manifest_url": manifest_url,
                    "channel": channel,
                    "auto_check": auto_check,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    if runtime_id is not None:
        rt = root / ".runtime"
        (rt / "python").mkdir(parents=True, exist_ok=True)
        (rt / "runtime.json").write_text(json.dumps({"id": runtime_id}) + "\n", encoding="utf-8")
        (rt / "python" / "python.exe").write_bytes(b"old runtime python\n")
    return root


def config_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    config_dir = root / "config"
    if not config_dir.is_dir():
        return result
    for path in sorted(config_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in {".yaml", ".yml", ".json"}:
            result[f"config/{path.name}"] = sha256_file(path)
    return result


OLD_FILES = {
    "src/rankwatch/__init__.py": '__version__ = "0.2.0"\n',
    "src/rankwatch/app.py": "# old app 0.2.0\nOLD_APP = True\n",
    "src/rankwatch/old_only.py": "OLD_ONLY = True\n",
    "docs/old.md": "# old docs 0.2.0\n",
    "docs/guide.md": "old guide\n",
    "README.md": "# Shower Rank 0.2.0\n",
    "使用说明.txt": "Shower Rank 0.2.0 使用说明\n",
    "config/settings.yaml": "app: shower-rank\nversion: 0.2.0\n",
    "config/boards.yaml": "boards:\n  - id: old-board\n",
    "config/taxonomy.yaml": "version: '1'\nnote: old-taxonomy\n",
}


def make_old_install(
    root: Path,
    *,
    update_url: str = "",
    runtime_id: str | None = None,
    db_user_version: int = 1,
    db_worker_pid: int | None = None,
) -> dict:
    """Create a 0.2.0 install tree with user data, old app files and a SQLite DB."""

    root.mkdir(parents=True, exist_ok=True)
    (root / "bootstrap").mkdir(exist_ok=True)
    (root / "VERSION").write_text("0.2.0\n", encoding="utf-8")
    (root / "bootstrap" / "VERSION").write_text("0.3.0\n", encoding="utf-8")
    old_files = dict(OLD_FILES)
    old_files["config/update.json"] = (
        json.dumps(
            {
                "schema": 1,
                "manifest_url": update_url,
                "channel": "stable",
                "auto_check": True,
            },
            indent=2,
        )
        + "\n"
    )
    for rel, content in old_files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    data = root / "data"
    data.mkdir(exist_ok=True)
    (data / "foo.txt").write_text("unmanaged user file\n", encoding="utf-8")
    (data / "custom").mkdir(exist_ok=True)
    (data / "custom" / "bar.txt").write_text("nested user file\n", encoding="utf-8")
    db_path = data / "rankwatch.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        con.execute("INSERT INTO notes (body) VALUES ('keep my data')")
        con.execute("INSERT INTO app_state (key, value) VALUES ('taxonomy_applied_version', '1')")
        if db_worker_pid is not None:
            con.execute(
                "INSERT OR REPLACE INTO app_state (key, value) VALUES ('worker_pid', ?)",
                (str(db_worker_pid),),
            )
        con.execute(f"PRAGMA user_version = {int(db_user_version)}")
        con.commit()
    finally:
        con.close()

    if runtime_id is not None:
        rt = root / ".runtime"
        (rt / "python").mkdir(parents=True, exist_ok=True)
        (rt / "runtime.json").write_text(
            json.dumps({"id": runtime_id, "python": "3.12.10"}) + "\n", encoding="utf-8"
        )
        (rt / "python" / "python.exe").write_bytes(b"old-runtime-python")
        (rt / "marker.txt").write_text("old runtime marker\n", encoding="utf-8")
    return {"old_files": old_files, "db_path": db_path, "data": data}


def write_old_installed(
    root: Path,
    *,
    runtime_id: str | None = None,
    version: str = "0.2.0",
    db_schema: int = 1,
) -> dict:
    data = {
        "schema": 1,
        "version": version,
        "bootstrap_version": "0.3.0",
        "runtime_id": runtime_id,
        "db_schema": db_schema,
        "config_hashes": config_hashes(root),
        "installed_at": "2026-01-01T00:00:00Z",
    }
    path = root / ".update" / "installed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def db_exec(db_path: Path, sql: str, params: tuple = ()) -> None:
    """Execute one statement with an explicitly closed connection (Windows file locks)."""

    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def set_worker_pid(root: Path, pid: int) -> None:
    db_path = root / "data" / "rankwatch.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT OR REPLACE INTO app_state (key, value) VALUES ('worker_pid', ?)",
            (str(pid),),
        )
        con.commit()
    finally:
        con.close()


def clear_worker_pid(root: Path) -> None:
    db_path = root / "data" / "rankwatch.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute("DELETE FROM app_state WHERE key = 'worker_pid'")
        con.commit()
    finally:
        con.close()


def dead_pid() -> int:
    """PID of a process that already exited (guaranteed not alive at call time)."""

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def db_rows(db_path: Path, table: str = "notes") -> list[tuple]:
    con = sqlite3.connect(db_path)
    try:
        return con.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
    finally:
        con.close()


def db_user_version(db_path: Path) -> int:
    con = sqlite3.connect(db_path)
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()


@pytest.fixture
def prepare_update(tmp_path, keys, static_server):
    """Build a release, create an old 0.2.0 tree, stage 0.3.0 into it.

    Returns a dict describing the prepared state.  By default the old tree has
    a matching ``.runtime`` (so app-only updates keep it untouched).
    """

    def _prepare(
        root: Path,
        *,
        version: str = NEW_VERSION,
        runtime: bool = False,
        old_runtime_id: str | None = RUNTIME_OLD,
        manifest_runtime_id: str = RUNTIME_OLD,
        app_overrides: dict[str, str | bytes | None] | None = None,
        manifest_mutator=None,
        old_kwargs: dict | None = None,
        directory: Path | None = None,
        write_installed: bool = True,
    ) -> dict:
        directory = directory or (tmp_path / "serve")
        release = build_release(
            directory,
            keys,
            version=version,
            runtime=runtime,
            runtime_id=manifest_runtime_id,
            app_overrides=app_overrides,
            manifest_mutator=manifest_mutator,
        )
        url = static_server(directory) + "/manifest.json"
        okw = dict(old_kwargs or {})
        okw.setdefault("update_url", url)
        okw.setdefault("runtime_id", old_runtime_id)
        make_old_install(root, **okw)
        old_installed = write_old_installed(root, runtime_id=old_runtime_id) if write_installed else None
        check = updater.perform_check(root, public_keys=keys.public_keys)
        assert check.state == "available", (check.state, check.error)
        staged = updater.stage_update(root, public_keys=keys.public_keys, check=check, retries=0)
        assert staged.get("ok") is True and staged.get("version") == version, staged
        return {
            "release": release,
            "url": url,
            "check": check,
            "staged": staged,
            "old_installed": old_installed,
            "directory": directory,
        }

    return _prepare


# ===========================================================================
# 1. Version parsing / comparison
# ===========================================================================


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.0.0", (0, 0, 0)),
        ("0.2.0", (0, 2, 0)),
        ("0.3.0", (0, 3, 0)),
        ("1.2.3", (1, 2, 3)),
        ("10.20.30", (10, 20, 30)),
        (" 0.3.0 ", (0, 3, 0)),
        ("1.2.3 ", (1, 2, 3)),
        ("0.3.0\n", (0, 3, 0)),
        ("1.0.0", (1, 0, 0)),
    ],
)
def test_parse_version_accepts_strict_stable_semver(value, expected):
    assert updater.parse_version(value) == expected
    assert isinstance(updater.parse_version(value), tuple)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0.3",
        "0.3.0.1",
        "v0.3.0",
        "0.3.0-beta",
        "0.3.0+build1",
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "a.b.c",
        "0.3.x",
        "  ",
        "1.2.3 4.5.6",
    ],
)
def test_parse_version_rejects_malformed_strings(value):
    with pytest.raises(updater.UpdateError):
        updater.parse_version(value)


@pytest.mark.parametrize("value", [None, 3, 3.0, ("0", "3", "0"), b"0.3.0"])
def test_parse_version_rejects_non_strings(value):
    with pytest.raises(updater.UpdateError):
        updater.parse_version(value)


def test_compare_versions():
    assert updater.compare_versions("0.2.0", "0.2.0") == 0
    assert updater.compare_versions(" 0.2.0 ", "0.2.0") == 0
    assert updater.compare_versions("0.3.0", "0.2.0") == 1
    assert updater.compare_versions("0.2.0", "0.3.0") == -1
    # Numeric, not lexicographic: "0.10.0" > "0.9.0"
    assert updater.compare_versions("0.10.0", "0.9.0") == 1
    assert updater.compare_versions("0.9.0", "0.10.0") == -1
    assert updater.compare_versions("1.0.0", "0.99.99") == 1
    assert updater.compare_versions("0.0.1", "0.0.0") == 1
    assert updater.compare_versions("10.0.0", "9.99.99") == 1


def test_compare_versions_propagates_parse_errors():
    with pytest.raises(updater.UpdateError):
        updater.compare_versions("0.3.0", "v0.2.0")


# ===========================================================================
# 2. Manifest validation
# ===========================================================================


def valid_manifest_dict() -> dict:
    return {
        "schema": 1,
        "product": "shower-rank",
        "channel": "stable",
        "version": "0.3.0",
        "published_at": "2026-12-01T00:00:00Z",
        "notes": "更新说明",
        "key_id": KEY_ID,
        "min_bootstrap": "0.3.0",
        "db_schema": 1,
        "app": {"file": "app-0.3.0.zip", "sha256": "a" * 64, "size": 10},
        "runtime": {"id": RUNTIME_OLD},
    }


def manifest_with(changes: dict[str, object]) -> dict:
    data = valid_manifest_dict()
    for path, value in changes.items():
        parts = path.split(".")
        target = data
        for part in parts[:-1]:
            target = target[part]
        if value is _MISSING:
            target.pop(parts[-1], None)
        else:
            target[parts[-1]] = value
    return data


def test_validate_manifest_accepts_valid_payload_and_parses_fields():
    data = valid_manifest_dict()
    manifest = updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")

    assert manifest.schema == 1
    assert manifest.product == "shower-rank"
    assert manifest.channel == "stable"
    assert manifest.version == "0.3.0"
    assert manifest.published_at == "2026-12-01T00:00:00Z"
    assert manifest.notes == "更新说明"
    assert manifest.key_id == KEY_ID
    assert manifest.min_bootstrap == "0.3.0"
    assert manifest.db_schema == 1
    assert manifest.app == updater.Artifact(file="app-0.3.0.zip", sha256="a" * 64, size=10)
    assert manifest.runtime == updater.RuntimeSpec(id=RUNTIME_OLD)
    assert manifest.runtime_url() is None
    assert manifest.app_url == "https://updates.example.com/stable/app-0.3.0.zip"
    assert manifest.manifest_url == "https://updates.example.com/stable/manifest.json"
    assert manifest.raw == data


def test_validate_manifest_runtime_with_file_and_uppercase_sha():
    data = manifest_with(
        {
            "runtime": {
                "id": RUNTIME_NEW,
                "file": "runtime-win.zip",
                "sha256": "B" * 64,
                "size": 2048,
            },
            "app.sha256": "C" * 64,
            "notes": "",
        }
    )
    manifest = updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")

    assert manifest.runtime == updater.RuntimeSpec(
        id=RUNTIME_NEW, file="runtime-win.zip", sha256="b" * 64, size=2048
    )
    assert manifest.runtime_url() == "https://updates.example.com/stable/runtime-win.zip"
    assert manifest.app.sha256 == "c" * 64
    assert manifest.notes == ""


def test_validate_manifest_runtime_without_file_accepts_missing_or_null_file():
    for runtime in ({"id": RUNTIME_OLD}, {"id": RUNTIME_OLD, "file": None}, {"id": RUNTIME_OLD, "file": ""}):
        manifest = updater.validate_manifest(
            manifest_with({"runtime": runtime}), "https://updates.example.com/stable/manifest.json"
        )
        assert manifest.runtime == updater.RuntimeSpec(id=RUNTIME_OLD)
        assert manifest.runtime_url() is None


@pytest.mark.parametrize("payload", [None, [], "manifest", 3, True])
def test_validate_manifest_rejects_non_object_payload(payload):
    with pytest.raises(updater.ManifestError, match="顶层必须是 JSON 对象"):
        updater.validate_manifest(payload, "https://updates.example.com/stable/manifest.json")


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"schema": 2}, "不支持的 manifest schema"),
        ({"schema": 0}, "schema 非法"),
        ({"schema": "1"}, "schema 非法"),
        ({"schema": True}, "schema 非法"),
        ({"schema": _MISSING}, "schema 非法"),
        ({"product": "other-product"}, "product 不匹配"),
        ({"product": _MISSING}, "product 必须是非空字符串"),
        ({"product": ""}, "product 必须是非空字符串"),
        ({"version": _MISSING}, "version 必须是非空字符串"),
        ({"version": ""}, "version 必须是非空字符串"),
        ({"channel": _MISSING}, "channel 必须是非空字符串"),
        ({"channel": ""}, "channel 必须是非空字符串"),
        ({"min_bootstrap": _MISSING}, "min_bootstrap 必须是非空字符串"),
        ({"min_bootstrap": ""}, "min_bootstrap 必须是非空字符串"),
        ({"published_at": _MISSING}, "published_at 必须是非空字符串"),
        ({"published_at": "  "}, "published_at 必须是非空字符串"),
        ({"notes": 123}, "notes 必须是字符串"),
        ({"notes": ["x"]}, "notes 必须是字符串"),
        ({"key_id": _MISSING}, "key_id 必须是非空字符串"),
        ({"key_id": ""}, "key_id 必须是非空字符串"),
        ({"db_schema": 0}, "db_schema 非法"),
        ({"db_schema": "1"}, "db_schema 非法"),
        ({"db_schema": True}, "db_schema 非法"),
        ({"db_schema": _MISSING}, "db_schema 非法"),
        ({"app": _MISSING}, "app 必须是对象"),
        ({"app": ["app.zip"]}, "app 必须是对象"),
        ({"app": "app.zip"}, "app 必须是对象"),
        ({"app.file": _MISSING}, "app.file 必须是非空字符串"),
        ({"app.file": ""}, "app.file 必须是非空字符串"),
        ({"app.file": "../evil.zip"}, "纯文件名"),
        ({"app.file": "sub/app.zip"}, "纯文件名"),
        ({"app.file": "sub\\app.zip"}, "纯文件名"),
        ({"app.file": "..zip"}, "纯文件名"),
        ({"app.file": ".hidden.zip"}, "纯文件名"),
        ({"app.file": "app 0.3.0.zip"}, "纯文件名"),
        ({"app.file": "app-0.3.0.tar.gz"}, "必须是 .zip"),
        ({"app.file": "app-0.3.0.exe"}, "必须是 .zip"),
        ({"app.sha256": _MISSING}, "app.sha256 必须是非空字符串"),
        ({"app.sha256": ""}, "app.sha256 必须是非空字符串"),
        ({"app.sha256": "abc"}, "64 位 SHA-256"),
        ({"app.sha256": "z" * 64}, "64 位 SHA-256"),
        ({"app.sha256": "a" * 63}, "64 位 SHA-256"),
        ({"app.sha256": "a" * 65}, "64 位 SHA-256"),
        ({"app.size": _MISSING}, "app.size 非法"),
        ({"app.size": -1}, "app.size 非法"),
        ({"app.size": 1.5}, "app.size 非法"),
        ({"app.size": "10"}, "app.size 非法"),
        ({"app.size": True}, "app.size 非法"),
        ({"runtime": _MISSING}, "runtime 必须是对象"),
        ({"runtime": []}, "runtime 必须是对象"),
        ({"runtime": "win-py312" }, "runtime 必须是对象"),
        ({"runtime.id": _MISSING}, "runtime.id 必须是非空字符串"),
        ({"runtime.id": ""}, "runtime.id 必须是非空字符串"),
        ({"runtime.file": "../runtime.zip"}, "纯文件名"),
        ({"runtime.file": "sub/runtime.zip"}, "纯文件名"),
        (
            {"runtime": {"id": RUNTIME_NEW, "file": "runtime.tar.gz", "sha256": "b" * 64, "size": 10}},
            "runtime.file 必须是 .zip",
        ),
        ({"runtime.file": "runtime.zip"}, "runtime.sha256 必须是非空字符串"),
    ],
)
def test_validate_manifest_rejects_invalid_fields(changes, match):
    data = manifest_with(changes)
    with pytest.raises(updater.ManifestError, match=match):
        updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")


def test_validate_manifest_malformed_version_raises_manifest_error():
    """BUG (reported): malformed version/min_bootstrap escape as plain UpdateError.

    Every other invalid manifest field raises ManifestError; for version strings
    validate_manifest() calls parse_version() directly, which raises the base
    UpdateError.  Callers that catch ManifestError specifically (e.g. a UI
    showing "更新清单无效") would miss this case.  Expected: ManifestError.
    """

    for changes in ({"version": "0.3"}, {"version": "v0.3.0"}, {"min_bootstrap": "0.3"}):
        data = manifest_with(changes)
        with pytest.raises(updater.ManifestError, match="版本号格式"):
            updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")


def test_validate_manifest_rejects_runtime_file_without_size():
    data = manifest_with(
        {
            "runtime": {
                "id": RUNTIME_NEW,
                "file": "runtime.zip",
                "sha256": "b" * 64,
            }
        }
    )
    with pytest.raises(updater.ManifestError, match="runtime.size 非法"):
        updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")


def test_validate_manifest_rejects_runtime_file_without_sha():
    data = manifest_with(
        {
            "runtime": {
                "id": RUNTIME_NEW,
                "file": "runtime.zip",
                "size": 12,
            }
        }
    )
    with pytest.raises(updater.ManifestError, match="runtime.sha256 必须是非空字符串"):
        updater.validate_manifest(data, "https://updates.example.com/stable/manifest.json")


# ===========================================================================
# 3. Signed manifest download (local HTTP + ephemeral Ed25519 keys)
# ===========================================================================


def test_fetch_manifest_accepts_signed_manifest_with_single_line_signature(
    serve_dir, keys, static_server
):
    manifest = app_manifest_for_fetch()
    raw = publish_manifest(serve_dir, manifest, keys.private_key)
    base = static_server(serve_dir)
    url = f"{base}/manifest.json"

    # The .sig file is one line of standard base64 holding a 64-byte Ed25519 signature.
    sig_text = (serve_dir / "manifest.json.sig").read_text(encoding="ascii")
    lines = sig_text.strip().splitlines()
    assert len(lines) == 1
    raw_sig = base64.b64decode(lines[0], validate=True)
    assert len(raw_sig) == 64
    keys.private_key.public_key().verify(raw_sig, raw)  # signature matches manifest bytes

    fetched = updater.fetch_manifest(url, public_keys=keys.public_keys)

    assert fetched.version == NEW_VERSION
    assert fetched.notes == manifest["notes"]
    assert fetched.manifest_url == url
    assert fetched.app.file == "app-0.3.0.zip"
    assert fetched.app_url == f"{base}/app-0.3.0.zip"
    assert fetched.runtime.id == RUNTIME_OLD
    assert fetched.runtime_url() is None
    assert fetched.raw == manifest


def test_fetch_manifest_accepts_public_key_object_directly(serve_dir, keys, static_server):
    manifest = app_manifest_for_fetch()
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"

    fetched = updater.fetch_manifest(
        url, public_keys={KEY_ID: keys.private_key.public_key()}
    )
    assert fetched.version == NEW_VERSION


def test_fetch_manifest_accepts_keys_dir(serve_dir, keys, static_server, tmp_path):
    manifest = app_manifest_for_fetch()
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    trust_dir = tmp_path / "trusted-keys"
    trust_dir.mkdir()
    (trust_dir / f"{KEY_ID}.pem").write_text(keys.public_pem, encoding="ascii")
    (trust_dir / "README.txt").write_text("not a key\n", encoding="utf-8")

    loaded = updater.load_public_keys(trust_dir)
    assert loaded == {KEY_ID: keys.public_pem}

    fetched = updater.fetch_manifest(url, keys_dir=trust_dir)
    assert fetched.version == NEW_VERSION


def test_fetch_manifest_rejects_tampered_manifest(serve_dir, keys, static_server):
    manifest = app_manifest_for_fetch()
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    # Attacker rewrites the payload after signing (notes/version changed).
    tampered = dict(manifest)
    tampered["notes"] = "tampered notes"
    (serve_dir / "manifest.json").write_text(
        json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with pytest.raises(updater.SignatureError, match="签名校验失败"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_tampered_signature(serve_dir, keys, static_server):
    manifest = app_manifest_for_fetch()
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    (serve_dir / "manifest.json.sig").write_text(
        base64.b64encode(b"\x00" * 64).decode("ascii") + "\n", encoding="ascii"
    )

    with pytest.raises(updater.SignatureError, match="签名校验失败"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_signature_from_untrusted_key(serve_dir, keys, static_server):
    attacker = Keys()
    manifest = app_manifest_for_fetch()
    # key_id claims to be the trusted release key, but it was signed by the attacker.
    publish_manifest(serve_dir, manifest, attacker.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"

    with pytest.raises(updater.SignatureError, match="签名校验失败"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


@pytest.mark.parametrize("unknown_key_id", ["release-2", "release-9", "attacker-key"])
def test_fetch_manifest_rejects_unknown_key_id(serve_dir, keys, static_server, unknown_key_id):
    manifest = app_manifest_for_fetch()
    manifest["key_id"] = unknown_key_id
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"

    with pytest.raises(updater.SignatureError, match="没有可用的更新公钥"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_unknown_key_id_with_keys_dir(serve_dir, keys, static_server, tmp_path):
    manifest = app_manifest_for_fetch()
    manifest["key_id"] = "release-77"
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    trust_dir = tmp_path / "trusted-keys"
    trust_dir.mkdir()
    (trust_dir / f"{KEY_ID}.pem").write_text(keys.public_pem, encoding="ascii")

    with pytest.raises(updater.SignatureError, match="没有可用的更新公钥"):
        updater.fetch_manifest(url, keys_dir=trust_dir)


@pytest.mark.parametrize(
    ("sig_text", "match"),
    [
        ("!!!not-base64!!!\n", "不是合法 Base64"),
        ("", "签名长度非法"),
        (base64.b64encode(b"short").decode("ascii") + "\n", "签名长度非法"),
        (base64.b64encode(b"\x00" * 63).decode("ascii") + "\n", "签名长度非法"),
        (base64.b64encode(b"\x00" * 65).decode("ascii") + "\n", "签名长度非法"),
    ],
)
def test_fetch_manifest_rejects_malformed_signature_encoding(
    serve_dir, keys, static_server, sig_text, match
):
    publish_manifest(serve_dir, app_manifest_for_fetch(), keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    (serve_dir / "manifest.json.sig").write_text(sig_text, encoding="ascii")

    with pytest.raises(updater.SignatureError, match=match):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_non_ed25519_public_key(serve_dir, keys, static_server):
    publish_manifest(serve_dir, app_manifest_for_fetch(), keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"
    ec_private = ec.generate_private_key(ec.SECP256R1())
    ec_pem = ec_private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")

    with pytest.raises(updater.SignatureError, match="Ed25519"):
        updater.fetch_manifest(url, public_keys={KEY_ID: ec_pem})

    with pytest.raises(updater.SignatureError, match="无法解析公钥"):
        updater.fetch_manifest(url, public_keys={KEY_ID: "-----BEGIN PUBLIC KEY-----\ngarbage\n"})


def test_fetch_manifest_rejects_manifest_without_key_id(serve_dir, keys, static_server):
    manifest = app_manifest_for_fetch()
    del manifest["key_id"]
    publish_manifest(serve_dir, manifest, keys.private_key)
    url = f"{static_server(serve_dir)}/manifest.json"

    with pytest.raises(updater.ManifestError, match="缺少 key_id"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_non_json_manifest(serve_dir, keys, static_server):
    serve_dir.mkdir(parents=True, exist_ok=True)
    raw = b"{ this is not json"
    (serve_dir / "manifest.json").write_bytes(raw)
    (serve_dir / "manifest.json.sig").write_text(
        sign_manifest(raw, keys.private_key) + "\n", encoding="ascii"
    )
    url = f"{static_server(serve_dir)}/manifest.json"

    with pytest.raises(updater.ManifestError, match="不是合法 JSON"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def test_fetch_manifest_rejects_signed_but_invalid_manifest(serve_dir, keys, static_server):
    # Signature is valid (trusted key signed the bytes) but schema/fields are invalid.
    for changes, match in (
        ({"schema": 2}, "不支持的 manifest schema"),
        ({"product": "evil"}, "product 不匹配"),
        ({"app.file": "../evil.zip"}, "纯文件名"),
        ({"runtime.file": "runtime.zip"}, "runtime.sha256 必须是非空字符串"),
    ):
        manifest = manifest_with(changes)
        publish_manifest(serve_dir, manifest, keys.private_key)
        url = f"{static_server(serve_dir)}/manifest.json"
        with pytest.raises(updater.ManifestError, match=match):
            updater.fetch_manifest(url, public_keys=keys.public_keys)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/manifest.json",
        "http://192.168.1.20/manifest.json",
        "http://127.0.0.1.evil.example/manifest.json",
        "http://localhost.evil.example/manifest.json",
        "https://",
        "ftp://127.0.0.1/manifest.json",
        "file:///C:/manifest.json",
        "http://0.0.0.0/manifest.json",
    ],
)
def test_fetch_manifest_rejects_non_https_non_loopback_urls(url, keys, monkeypatch):
    def _bomb(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("network access attempted before URL validation")

    monkeypatch.setattr(updater, "_http_get_bytes", _bomb)
    monkeypatch.setattr(updater.urllib.request, "urlopen", _bomb)

    with pytest.raises(updater.ManifestError):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


@pytest.mark.parametrize(
    "url",
    [
        "https://updates.example.com/stable/manifest.json",
        "http://127.0.0.1:8765/manifest.json",
        "http://localhost:8765/manifest.json",
        "http://[::1]:8765/manifest.json",
    ],
)
def test_validate_url_allows_https_and_loopback_http(url):
    assert updater._validate_url(url, what="manifest_url") == url


def test_fetch_manifest_http_errors(serve_dir, keys, static_server, tmp_path):
    url = f"{static_server(serve_dir)}/manifest.json"
    # Nothing published yet -> 404 for the manifest.
    with pytest.raises(updater.DownloadError, match="HTTP 404"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)

    # Manifest exists but the detached signature is missing.
    (serve_dir / "manifest.json").write_text(
        json.dumps(valid_manifest_dict(), ensure_ascii=False), encoding="utf-8"
    )
    with pytest.raises(updater.DownloadError, match="签名.*HTTP 404|HTTP 404"):
        updater.fetch_manifest(url, public_keys=keys.public_keys)


def app_manifest_for_fetch() -> dict:
    """A fully valid manifest dict (the artifacts need not exist for fetch tests)."""
    data = valid_manifest_dict()
    data["app"] = {"file": "app-0.3.0.zip", "sha256": "a" * 64, "size": 321}
    data["runtime"] = {"id": RUNTIME_OLD}
    return data


# ===========================================================================
# 4. Config / installed state / worker guard helpers
# ===========================================================================


def test_load_update_config_defaults_and_overrides(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    defaults = updater.load_update_config(root)
    assert defaults == {
        "schema": 1,
        "manifest_url": "",
        "channel": "stable",
        "auto_check": True,
    }

    (root / "config").mkdir()
    (root / "config" / "update.json").write_text(
        json.dumps({"manifest_url": "https://updates.example.com/stable/manifest.json", "channel": "beta"}),
        encoding="utf-8",
    )
    loaded = updater.load_update_config(root)
    assert loaded["manifest_url"] == "https://updates.example.com/stable/manifest.json"
    assert loaded["channel"] == "beta"
    assert loaded["auto_check"] is True

    # data/config/update.json overlays the bundled config.
    user_dir = root / "data" / "config"
    user_dir.mkdir(parents=True)
    (user_dir / "update.json").write_text(
        json.dumps({"channel": "stable", "auto_check": False, "manifest_url": "https://user.example/feed/manifest.json"}),
        encoding="utf-8",
    )
    loaded = updater.load_update_config(root)
    assert loaded["manifest_url"] == "https://user.example/feed/manifest.json"
    assert loaded["channel"] == "stable"
    assert loaded["auto_check"] is False

    # RANKWATCH_UPDATE_URL wins over all files.
    monkeypatch.setenv("RANKWATCH_UPDATE_URL", "http://127.0.0.1:9999/manifest.json")
    assert updater.load_update_config(root)["manifest_url"] == "http://127.0.0.1:9999/manifest.json"

    # Invalid values fall back to safe defaults instead of crashing.
    (user_dir / "update.json").write_text(
        json.dumps({"channel": "  ", "auto_check": "yes", "manifest_url": 42}), encoding="utf-8"
    )
    (root / "config" / "update.json").write_text("not json", encoding="utf-8")
    monkeypatch.delenv("RANKWATCH_UPDATE_URL")
    loaded = updater.load_update_config(root)
    assert loaded["manifest_url"] == ""
    assert loaded["channel"] == "stable"
    assert loaded["auto_check"] is True


def test_load_update_config_honours_rankwatch_data_dir(tmp_path, monkeypatch):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")
    alt = root / "altdata" / "config"
    alt.mkdir(parents=True)
    (alt / "update.json").write_text(
        json.dumps({"manifest_url": "https://alt.example/feed/manifest.json"}), encoding="utf-8"
    )
    monkeypatch.setenv("RANKWATCH_DATA_DIR", "altdata")
    loaded = updater.load_update_config(root)
    assert loaded["manifest_url"] == "https://alt.example/feed/manifest.json"


def test_read_local_version_and_runtime_id(tmp_path):
    root = tmp_path / "root"
    make_check_root(root, version="0.2.0", runtime_id=RUNTIME_OLD)
    assert updater.read_local_version(root) == "0.2.0"
    assert updater.read_bootstrap_version(root) == "0.3.0"
    assert updater.read_runtime_id(root) == RUNTIME_OLD

    (root / "VERSION").write_text("not-a-version\n", encoding="utf-8")
    with pytest.raises(updater.UpdateError):
        updater.read_local_version(root)
    (root / "VERSION").unlink()
    with pytest.raises(updater.UpdateError):
        updater.read_local_version(root)

    # Missing/invalid bootstrap VERSION and runtime.json degrade gracefully.
    (root / "bootstrap" / "VERSION").write_text("garbage\n", encoding="utf-8")
    assert updater.read_bootstrap_version(root) == "0.0.0"
    (root / "bootstrap" / "VERSION").unlink()
    assert updater.read_bootstrap_version(root) == "0.0.0"
    (root / ".runtime" / "runtime.json").write_text("{bad json", encoding="utf-8")
    assert updater.read_runtime_id(root) is None
    (root / ".runtime" / "runtime.json").write_text(json.dumps({"id": "  "}), encoding="utf-8")
    assert updater.read_runtime_id(root) is None


def test_ensure_installed_state_bootstraps_and_backfills(tmp_path):
    root = tmp_path / "root"
    make_check_root(root, version="0.3.0", runtime_id=RUNTIME_OLD)
    db_path = root / "data" / "rankwatch.db"
    db_path.parent.mkdir(parents=True)
    db_exec(db_path, "PRAGMA user_version = 1")

    created = updater.ensure_installed_state(root)
    assert created["schema"] == 1
    assert created["version"] == "0.3.0"
    assert created["bootstrap_version"] == "0.3.0"
    assert created["runtime_id"] == RUNTIME_OLD
    assert created["db_schema"] == 1
    assert created["config_hashes"] == config_hashes(root)
    assert created["installed_at"].endswith("Z")
    assert updater.get_installed(root) == created

    # A second call returns the existing record unchanged (idempotent).
    again = updater.ensure_installed_state(root)
    assert again == created

    # Legacy/partial installed.json gets missing fields backfilled in place.
    partial = {
        "schema": 1,
        "version": "0.2.0",
        "db_schema": 1,
        "installed_at": "2026-01-01T00:00:00Z",
    }
    (root / ".update" / "installed.json").write_text(json.dumps(partial), encoding="utf-8")
    healed = updater.ensure_installed_state(root)
    assert healed["version"] == "0.2.0"
    assert healed["installed_at"] == "2026-01-01T00:00:00Z"
    assert healed["runtime_id"] == RUNTIME_OLD
    assert healed["bootstrap_version"] == "0.3.0"
    assert healed["config_hashes"] == config_hashes(root)
    assert updater.get_installed(root) == healed


def test_worker_alive_detects_live_pid_and_rejects_dead_or_invalid(tmp_path):
    root = tmp_path / "root"
    db_path = root / "data" / "rankwatch.db"
    db_path.parent.mkdir(parents=True)
    db_exec(db_path, "CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")

    # No worker_pid row -> no worker.
    assert updater.worker_alive(root) is False

    # Current pytest process is alive -> worker is considered alive.
    db_exec(db_path, "INSERT OR REPLACE INTO app_state VALUES ('worker_pid', ?)", (str(os.getpid()),))
    assert updater.worker_alive(root) is True
    assert updater._pid_alive(os.getpid()) is True

    # A pid that belonged to an already exited process -> dead.
    gone = dead_pid()
    db_exec(db_path, "INSERT OR REPLACE INTO app_state VALUES ('worker_pid', ?)", (str(gone),))
    assert updater.worker_alive(root) is False

    # Invalid/legacy values do not crash and are treated as "not alive".
    for value in ("not-a-pid", "", "0", "-5"):
        db_exec(db_path, "INSERT OR REPLACE INTO app_state VALUES ('worker_pid', ?)", (value,))
        assert updater.worker_alive(root) is False, value

    # _pid_alive guards against nonsense input.
    for value in (0, -1, True, False, None, "123", 3.5):
        assert updater._pid_alive(value) is False  # type: ignore[arg-type]


def test_worker_alive_without_db_or_with_unreadable_db_is_conservative(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert updater.worker_alive(root) is False  # no DB at all

    # Unreadable DB: conservative True (never swap files if liveness is unknown).
    # Use a separate root per scenario: on Windows SQLite may keep a handle on a
    # corrupt DB alive until garbage collection, which would block unlinking it.
    corrupt_root = tmp_path / "root-corrupt"
    corrupt_db = corrupt_root / "data" / "rankwatch.db"
    corrupt_db.parent.mkdir(parents=True)
    corrupt_db.write_bytes(b"this is not a sqlite database at all")
    assert updater.worker_alive(corrupt_root) is True

    # DB exists with app_state table missing -> also conservative True.
    other_root = tmp_path / "root-other"
    other_db = other_root / "data" / "rankwatch.db"
    other_db.parent.mkdir(parents=True)
    db_exec(other_db, "CREATE TABLE other (x INTEGER)")
    assert updater.worker_alive(other_root) is True


def test_worker_alive_honours_rankwatch_db_override(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    custom_db = tmp_path / "elsewhere" / "custom.db"
    custom_db.parent.mkdir()
    db_exec(custom_db, "CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")
    db_exec(custom_db, "INSERT INTO app_state VALUES ('worker_pid', ?)", (str(os.getpid()),))
    monkeypatch.setenv("RANKWATCH_DB", str(custom_db))
    assert updater.worker_alive(root) is True


# ===========================================================================
# 5. perform_check
# ===========================================================================


def _publish_check_manifest(
    serve_dir: Path,
    keys: Keys,
    *,
    version: str = NEW_VERSION,
    runtime_id: str = RUNTIME_OLD,
    runtime_file: str | None = None,
    runtime_size: int | None = None,
    app_size: int = 12345,
    min_bootstrap: str = "0.3.0",
    db_schema: int = 1,
    channel: str = "stable",
    notes: str | None = None,
    key_id: str | None = None,
    signer: Ed25519PrivateKey | None = None,
) -> dict:
    manifest = {
        "schema": 1,
        "product": "shower-rank",
        "channel": channel,
        "version": version,
        "published_at": "2026-12-01T00:00:00Z",
        "notes": f"Release {version} notes" if notes is None else notes,
        "key_id": key_id or KEY_ID,
        "min_bootstrap": min_bootstrap,
        "db_schema": db_schema,
        "app": {"file": f"app-{version}.zip", "sha256": "a" * 64, "size": app_size},
        "runtime": {"id": runtime_id},
    }
    if runtime_file:
        manifest["runtime"].update(
            {
                "file": runtime_file,
                "sha256": "b" * 64,
                "size": runtime_size if runtime_size is not None else 0,
            }
        )
    publish_manifest(serve_dir, manifest, signer or keys.private_key)
    return manifest


def test_perform_check_not_configured_writes_state_but_keeps_existing_install(tmp_path):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")
    check = updater.perform_check(root, public_keys={})

    assert check.state == "not_configured"
    assert check.available is False
    assert check.update_available is False
    assert check.current_version == "0.2.0"
    assert check.latest_version is None
    assert check.error is None
    assert check.manifest_url is None
    assert check.channel == "stable"

    state = updater.get_state(root)
    assert state["state"] == "not_configured"
    assert state["last_check_ok"] is False
    assert state["last_error"] is None
    assert state["current_version"] == "0.2.0"
    assert state["update_available"] is False
    assert state["latest_version"] is None
    assert state["latest_notes"] == ""
    assert state["last_checked_at"].endswith("Z")
    assert state["download"] == {"status": "idle", "percent": 0, "message": "", "error": None}
    assert state["last_apply"] == {
        "ok": None,
        "rolled_back": False,
        "version": None,
        "error": None,
        "at": None,
    }
    installed = updater.get_installed(root)
    assert installed is not None
    assert installed["version"] == "0.2.0"
    assert installed["config_hashes"] == config_hashes(root)


def test_perform_check_up_to_date(serve_dir, keys, static_server, tmp_path):
    for remote_version in (OLD_VERSION, "0.1.9"):
        root = tmp_path / f"root-{remote_version}"
        _publish_check_manifest(serve_dir, keys, version=remote_version, notes="old notes")
        url = f"{static_server(serve_dir)}/manifest.json"
        make_check_root(root, manifest_url=url)
        check = updater.perform_check(root, public_keys=keys.public_keys)

        assert check.state == "up_to_date"
        assert check.available is False
        assert check.update_available is False
        assert check.current_version == OLD_VERSION
        assert check.latest_version == remote_version
        assert check.notes == "old notes"
        assert check.error is None
        assert check.app_size == 12345

        state = updater.get_state(root)
        assert state["state"] == "up_to_date"
        assert state["last_check_ok"] is True
        assert state["last_error"] is None
        assert state["update_available"] is False
        assert state["latest_version"] == remote_version
        assert state["latest_notes"] == "old notes"
        assert state["app_size"] == 12345


def test_perform_check_available(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(
        serve_dir,
        keys,
        notes="新增功能",
        app_size=43210,
        runtime_file="runtime-win.zip",
        runtime_size=98765,
    )
    base = static_server(serve_dir)
    url = f"{base}/manifest.json"
    # Local runtime matches the manifest -> no runtime download needed.
    make_check_root(root, manifest_url=url, runtime_id=RUNTIME_OLD)
    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "available"
    assert check.available is True
    assert check.update_available is True
    assert check.current_version == OLD_VERSION
    assert check.latest_version == NEW_VERSION
    assert check.notes == "新增功能"
    assert check.error is None
    assert check.published_at == "2026-12-01T00:00:00Z"
    assert check.app_size == 43210
    assert check.runtime_size == 98765
    assert check.needs_runtime is False
    assert check.requires_full_package is False
    assert check.channel == "stable"
    assert check.manifest_url == url
    assert check.manifest is not None and check.manifest["version"] == NEW_VERSION

    state = updater.get_state(root)
    assert state["state"] == "available"
    assert state["last_check_ok"] is True
    assert state["last_error"] is None
    assert state["update_available"] is True
    assert state["latest_version"] == NEW_VERSION
    assert state["latest_notes"] == "新增功能"
    assert state["app_size"] == 43210
    assert state["runtime_size"] == 98765
    assert state["needs_runtime"] is False
    assert state["requires_full_package"] is False
    assert state["current_version"] == OLD_VERSION


def test_perform_check_needs_runtime(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(
        serve_dir,
        keys,
        runtime_id=RUNTIME_NEW,
        runtime_file="runtime-win-v2.zip",
        runtime_size=22222,
        app_size=11111,
    )
    make_check_root(
        root,
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
        runtime_id=RUNTIME_OLD,
    )
    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "available"
    assert check.available is True
    assert check.update_available is True
    assert check.needs_runtime is True
    assert check.requires_full_package is False
    assert check.runtime_size == 22222
    state = updater.get_state(root)
    assert state["needs_runtime"] is True
    assert state["requires_full_package"] is False
    assert state["update_available"] is True


def test_perform_check_requires_full_package_when_bootstrap_too_old(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys, min_bootstrap="0.3.0")
    make_check_root(
        root,
        bootstrap_version="0.2.0",
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
        runtime_id=RUNTIME_OLD,
    )
    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "requires_full_package"
    assert check.update_available is True
    assert check.available is False
    assert check.requires_full_package is True
    assert check.needs_runtime is False
    assert check.error is None
    state = updater.get_state(root)
    assert state["state"] == "requires_full_package"
    assert state["update_available"] is True
    assert state["requires_full_package"] is True
    assert state["last_check_ok"] is True


def test_perform_check_requires_full_package_when_runtime_missing_from_manifest(
    serve_dir, keys, static_server, tmp_path
):
    root = tmp_path / "root"
    # Manifest bumps runtime id but provides no runtime file -> must install full package.
    _publish_check_manifest(serve_dir, keys, runtime_id=RUNTIME_NEW, runtime_file=None)
    make_check_root(
        root,
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
        runtime_id=RUNTIME_OLD,
    )
    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "requires_full_package"
    assert check.update_available is True
    assert check.available is False
    assert check.requires_full_package is True
    assert check.needs_runtime is True
    assert check.error is None
    state = updater.get_state(root)
    assert state["state"] == "requires_full_package"
    assert state["requires_full_package"] is True
    assert state["needs_runtime"] is True
    assert state["last_check_ok"] is True


def test_perform_check_up_to_date_takes_precedence_over_bootstrap(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys, version=OLD_VERSION, min_bootstrap="9.9.9")
    make_check_root(
        root,
        bootstrap_version="0.2.0",
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
    )
    check = updater.perform_check(root, public_keys=keys.public_keys)
    assert check.state == "up_to_date"
    assert check.update_available is False


def test_perform_check_uses_manifest_url_argument_and_env_override(serve_dir, keys, static_server, tmp_path):
    _publish_check_manifest(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")

    # Explicit argument overrides the empty config.
    check = updater.perform_check(root, manifest_url=url, public_keys=keys.public_keys)
    assert check.state == "available"
    assert check.manifest_url == url

    # Environment variable override also works with no config URL.
    root2 = tmp_path / "root2"
    make_check_root(root2, manifest_url="")
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("RANKWATCH_UPDATE_URL", url)
        check2 = updater.perform_check(root2, public_keys=keys.public_keys)
    finally:
        monkeypatch.undo()
    assert check2.state == "available"
    assert check2.manifest_url == url


def test_perform_check_channel_mismatch_is_error_state(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys, channel="stable")
    make_check_root(
        root,
        channel="beta",
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
    )
    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "error"
    assert check.available is False
    assert check.update_available is False
    assert check.error is not None and "频道不匹配" in check.error
    state = updater.get_state(root)
    assert state["state"] == "error"
    assert state["last_check_ok"] is False
    assert "频道不匹配" in state["last_error"]
    assert state["update_available"] is False


def test_perform_check_rejects_db_newer_than_manifest(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys, db_schema=1)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    db_path = root / "data" / "rankwatch.db"
    db_path.parent.mkdir(parents=True)
    db_exec(db_path, "PRAGMA user_version = 7")

    check = updater.perform_check(root, public_keys=keys.public_keys)

    assert check.state == "error"
    assert check.available is False
    assert check.error is not None and "数据库 schema" in check.error
    assert updater.get_state(root)["last_check_ok"] is False
    assert "数据库 schema" in updater.get_state(root)["last_error"]


def test_perform_check_captures_download_signature_and_manifest_errors(serve_dir, keys, static_server, tmp_path):
    # 1) Server has no manifest at all -> HTTP 404 becomes an error state.
    root = tmp_path / "root-404"
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    check = updater.perform_check(root, public_keys=keys.public_keys)
    assert check.state == "error"
    assert check.error is not None and "HTTP 404" in check.error

    # 2) Tampered manifest -> signature error captured, never raised.
    _publish_check_manifest(serve_dir, keys)
    (serve_dir / "manifest.json").write_text(
        (serve_dir / "manifest.json").read_text(encoding="utf-8") + " ", encoding="utf-8"
    )
    root2 = tmp_path / "root-tampered"
    make_check_root(root2, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    check2 = updater.perform_check(root2, public_keys=keys.public_keys)
    assert check2.state == "error"
    assert check2.error is not None and "签名" in check2.error
    assert updater.get_state(root2)["last_check_ok"] is False

    # 3) Malformed JSON from a server -> error state, not a crash.
    serve_bad = tmp_path / "serve-bad"
    serve_bad.mkdir()
    (serve_bad / "manifest.json").write_text("{oops", encoding="utf-8")
    (serve_bad / "manifest.json.sig").write_text("AAAA\n", encoding="ascii")
    root3 = tmp_path / "root-bad"
    make_check_root(root3, manifest_url=f"{static_server(serve_bad)}/manifest.json")
    check3 = updater.perform_check(root3, public_keys=keys.public_keys)
    assert check3.state == "error"
    assert check3.error is not None and "JSON" in check3.error

    # 4) Missing VERSION file -> error state instead of an exception.
    root4 = tmp_path / "root-noversion"
    root4.mkdir()
    check4 = updater.perform_check(root4, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    assert check4.state == "error"
    assert check4.error is not None


def test_perform_check_captures_unreachable_server(tmp_path, keys):
    # Bind a loopback port, then close it so connection is deterministically refused.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    root = tmp_path / "root"
    make_check_root(root, manifest_url=f"http://127.0.0.1:{port}/manifest.json")
    check = updater.perform_check(root, public_keys=keys.public_keys, timeout=1.0)
    assert check.state == "error"
    assert check.error is not None
    assert "下载失败" in check.error or "超时" in check.error
    assert updater.get_state(root)["last_check_ok"] is False


def test_perform_check_preserves_download_last_apply_and_unknown_state_fields(
    serve_dir, keys, static_server, tmp_path
):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    seed = {
        "download": {"status": "done", "percent": 100, "message": "已下载", "error": None},
        "last_apply": {
            "ok": False,
            "rolled_back": True,
            "version": "0.1.0",
            "error": "old failure",
            "at": "2026-01-01T00:00:00Z",
        },
        "custom_note": "keep-me",
    }
    (root / ".update").mkdir(parents=True, exist_ok=True)
    (root / ".update" / "state.json").write_text(json.dumps(seed), encoding="utf-8")
    pending = {"version": NEW_VERSION, "needs_runtime": False, "staged_at": "2026-01-01T00:00:00Z"}
    (root / ".update" / "pending.json").write_text(json.dumps(pending), encoding="utf-8")

    check = updater.perform_check(root, public_keys=keys.public_keys)
    assert check.state == "available"

    state = updater.get_state(root)
    assert state["download"] == seed["download"]
    assert state["last_apply"] == seed["last_apply"]
    assert state["custom_note"] == "keep-me"
    assert state["state"] == "available"
    assert state["update_available"] is True
    assert updater.get_pending(root) == pending


def test_get_state_defaults_when_state_file_missing(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    state = updater.get_state(root)
    assert state["schema"] == 1
    assert state["state"] == "unknown"
    assert state["current_version"] == "0.0.0"
    assert state["download"] == {"status": "idle", "percent": 0, "message": "", "error": None}
    assert state["last_apply"]["ok"] is None
    assert state["last_apply"]["rolled_back"] is False
    assert state["last_checked_at"] is None


def test_perform_check_write_state_false_leaves_state_file_untouched(
    serve_dir, keys, static_server, tmp_path
):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    check = updater.perform_check(root, public_keys=keys.public_keys, write_state=False)
    assert check.state == "available"
    assert not (root / ".update" / "state.json").exists()

    # Existing state is also left alone when write_state=False.
    seed_text = json.dumps({"state": "custom", "download": {"status": "done"}})
    (root / ".update").mkdir(parents=True, exist_ok=True)
    (root / ".update" / "state.json").write_text(seed_text, encoding="utf-8")
    check2 = updater.perform_check(root, public_keys=keys.public_keys, write_state=False)
    assert check2.state == "available"
    assert (root / ".update" / "state.json").read_text(encoding="utf-8") == seed_text


# ===========================================================================
# 6. stage_update
# ===========================================================================


def test_stage_update_app_only_happy_path(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    release = build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url, runtime_id=RUNTIME_OLD)
    progress: list[tuple[float, str]] = []

    result = updater.stage_update(
        root,
        public_keys=keys.public_keys,
        retries=0,
        progress_cb=lambda percent, message: progress.append((percent, message)),
    )

    assert result["ok"] is True
    assert result["version"] == NEW_VERSION
    assert result["needs_runtime"] is False
    assert "already_staged" not in result
    assert result["staged_at"].endswith("Z")

    pending = updater.get_pending(root)
    assert pending is not None
    assert pending["schema"] == 1
    assert pending["version"] == NEW_VERSION
    assert pending["manifest"] == release["manifest"]
    assert pending["manifest_url"] == url
    assert pending["staging_dir"] == f".update/staging/{NEW_VERSION}"
    assert pending["app_dir"] == "app"
    assert pending["runtime_dir"] is None
    assert pending["needs_runtime"] is False
    assert pending["staged_at"] == result["staged_at"]

    staging = root / ".update" / "staging" / NEW_VERSION
    app_dir = staging / "app"
    assert (app_dir / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    expected_files = new_app_files(NEW_VERSION)
    for rel, content in expected_files.items():
        assert (app_dir / rel).read_text(encoding="utf-8") == content, rel
    assert not (staging / ".runtime").exists()  # app-only update must not stage a runtime
    assert not (staging / ".tmp").exists()

    # Artifact is downloaded under downloads/<version>/ and verified.
    downloaded = root / ".update" / "downloads" / NEW_VERSION / "app-0.3.0.zip"
    assert downloaded.is_file()
    assert sha256_file(downloaded) == release["manifest"]["app"]["sha256"]

    state = updater.get_state(root)
    assert state["download"] == {
        "status": "done",
        "percent": 100,
        "message": "更新已下载完成，等待重启安装",
        "error": None,
    }
    assert state["state"] == "available"
    assert state["update_available"] is True
    assert state["latest_version"] == NEW_VERSION

    # Progress callback starts at 0, ends at 100, and stays in range.
    assert progress[0][0] == 0.0
    assert progress[-1] == (100.0, "更新已下载完成")
    assert all(0.0 <= percent <= 100.0 for percent, _ in progress)
    assert any("正在下载应用更新" in message for _, message in progress)


def test_stage_update_is_idempotent_and_preserves_last_apply(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)
    seed_apply = {
        "ok": True,
        "rolled_back": False,
        "version": "0.2.0",
        "error": None,
        "at": "2026-01-01T00:00:00Z",
    }
    (root / ".update").mkdir(parents=True, exist_ok=True)
    (root / ".update" / "state.json").write_text(
        json.dumps({"last_apply": seed_apply}), encoding="utf-8"
    )

    first = updater.stage_update(root, public_keys=keys.public_keys, retries=0)
    assert first["ok"] is True and first["version"] == NEW_VERSION
    pending_first = updater.get_pending(root)
    mtime_after_first = (root / ".update" / "staging" / NEW_VERSION / "app" / "VERSION").stat().st_mtime_ns

    second = updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert second == {
        "ok": True,
        "version": NEW_VERSION,
        "needs_runtime": False,
        "already_staged": True,
    }
    assert updater.get_pending(root) == pending_first
    state = updater.get_state(root)
    assert state["download"]["status"] == "done"
    assert state["download"]["percent"] == 100
    assert state["download"]["error"] is None
    assert state["last_apply"] == seed_apply
    assert (root / ".update" / "staging" / NEW_VERSION / "app" / "VERSION").stat().st_mtime_ns == mtime_after_first

    # The idempotent fast path does not need the network: passing the existing
    # check object keeps working even after the server is gone (tested indirectly
    # by the unchanged staging dir) and re-running stage_update with a cached
    # check must not re-download.
    cached = updater.perform_check(root, public_keys=keys.public_keys)
    assert cached.state == "available"
    third = updater.stage_update(root, public_keys=keys.public_keys, check=cached, retries=0)
    assert third["already_staged"] is True


def test_stage_update_up_to_date_returns_without_pending(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys, version=NEW_VERSION)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, version=NEW_VERSION, manifest_url=url)

    result = updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert result == {"ok": True, "up_to_date": True, "version": NEW_VERSION}
    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging").exists()
    state = updater.get_state(root)
    assert state["state"] == "up_to_date"
    assert state["download"]["status"] == "idle"


def test_stage_update_rejects_not_configured_error_and_requires_full(serve_dir, keys, static_server, tmp_path):
    # not_configured
    root = tmp_path / "root-none"
    make_check_root(root, manifest_url="")
    with pytest.raises(updater.UpdateError, match="当前没有可下载的更新"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)
    assert updater.get_pending(root) is None

    # check state == error (404 manifest)
    root2 = tmp_path / "root-404"
    make_check_root(root2, manifest_url=f"{static_server(serve_dir)}/manifest.json")
    with pytest.raises(updater.UpdateError, match="HTTP 404"):
        updater.stage_update(root2, public_keys=keys.public_keys, retries=0)
    assert updater.get_pending(root2) is None

    # requires_full_package (bootstrap too old)
    _publish_check_manifest(serve_dir, keys, min_bootstrap="0.3.0")
    root3 = tmp_path / "root-full"
    make_check_root(
        root3,
        bootstrap_version="0.2.0",
        manifest_url=f"{static_server(serve_dir)}/manifest.json",
    )
    with pytest.raises(updater.UpdateError, match="完整安装包"):
        updater.stage_update(root3, public_keys=keys.public_keys, retries=0)
    assert updater.get_pending(root3) is None
    assert not (root3 / ".update" / "staging").exists()


def test_stage_update_rejects_sha_mismatch(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(
        serve_dir,
        keys,
        manifest_mutator=lambda m: m["app"].__setitem__("sha256", "0" * 64),
    )
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)

    with pytest.raises(updater.PackageError, match="SHA-256 校验失败"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    assert not (root / ".update" / "staging" / f".tmp-{NEW_VERSION}-{os.getpid()}").exists()
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert state["download"]["percent"] == 0
    assert "SHA-256" in state["download"]["error"]
    assert state["state"] == "available"  # check itself succeeded; staging failed


@pytest.mark.parametrize("size_delta", [-5, +10])
def test_stage_update_rejects_size_mismatch(serve_dir, keys, static_server, tmp_path, size_delta):
    root = tmp_path / "root"
    build_release(
        serve_dir,
        keys,
        manifest_mutator=lambda m: m["app"].__setitem__("size", m["app"]["size"] + size_delta),
    )
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)

    with pytest.raises(updater.PackageError, match="大小"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert state["download"]["error"]


def test_stage_update_rejects_bad_zip(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    serve_dir.mkdir(parents=True, exist_ok=True)
    bad_app = serve_dir / "app-0.3.0.zip"
    bad_app.write_bytes(b"this is definitely not a zip archive")
    manifest = app_manifest(bad_app)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    with pytest.raises(updater.PackageError, match="不是合法 zip 文件"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    assert updater.get_state(root)["download"]["status"] == "error"


@pytest.mark.parametrize(
    ("bad_name", "match"),
    [
        ("../evil.txt", "路径穿越|非法路径"),
        ("app/../../evil.txt", "路径穿越"),
        ("/abs.txt", "绝对路径"),
        ("C:/evil.txt", "绝对路径"),
        # zipfile normalises backslashes to "/" when reading on Windows, so this
        # is rejected either as an illegal path or as a non-whitelisted top dir.
        ("sub\\evil.txt", "白名单外路径|非法路径"),
        ("evil.txt", "白名单外路径"),
        ("data/evil.txt", "白名单外路径"),
        ("bootstrap/evil.py", "白名单外路径"),
        (".update/evil.json", "白名单外路径"),
        (".runtime/python/python.exe", "白名单外路径"),
    ],
)
def test_stage_update_rejects_zip_traversal_and_illegal_entries(
    serve_dir, keys, static_server, tmp_path, bad_name, match
):
    root = tmp_path / "root"
    build_release(serve_dir, keys, extra_entries=[(bad_name, b"malicious payload")])
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    with pytest.raises(updater.PackageError, match=match):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    # Nothing escaped into the install root or the .update directory.
    assert not (root / "evil.txt").exists()
    assert not (root / ".update" / "evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()
    assert not (root / "abs.txt").exists()
    assert not (root / "sub").exists()
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION  # install root untouched
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert state["download"]["error"]


@pytest.mark.parametrize(
    ("remove", "match"),
    [
        (("config/update.json",), "缺少必需内容：config/update.json"),
        (("使用说明.txt",), "缺少必需内容：使用说明.txt"),
        (("README.md",), "缺少必需内容：README.md"),
        (("docs/UPDATE.md", "docs/x.md"), "缺少必需内容：docs"),
        (("src/rankwatch/app.py",), "缺少必需内容：src/rankwatch/app.py"),
    ],
)
def test_stage_update_rejects_app_zip_missing_required_files(
    serve_dir, keys, static_server, tmp_path, remove, match
):
    root = tmp_path / "root"
    app = make_app_zip(serve_dir / "app-0.3.0.zip", NEW_VERSION, remove=remove)
    manifest = app_manifest(app)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    with pytest.raises(updater.PackageError, match=match):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()


def test_stage_update_rejects_app_zip_version_mismatch(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    # Zip contents say 0.2.9 while the signed manifest (and filename) say 0.3.0.
    app = make_app_zip(serve_dir / "app-0.3.0.zip", "0.2.9")
    manifest = app_manifest(app, NEW_VERSION)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    with pytest.raises(updater.PackageError, match="与清单版本.*不一致"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()


def test_stage_update_rejects_missing_artifact_on_server(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    release = build_release(serve_dir, keys, publish=False)
    # Publish the manifest but delete the app zip so the artifact request 404s.
    publish_manifest(serve_dir, release["manifest"], keys.private_key)
    release["app"].unlink()
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json")

    with pytest.raises(updater.DownloadError, match="HTTP 404"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert "HTTP 404" in state["download"]["error"]


def test_stage_update_runtime_needs_runtime(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    release = build_release(serve_dir, keys, runtime=True, runtime_id=RUNTIME_NEW)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url, runtime_id=RUNTIME_OLD)  # old runtime differs
    progress: list[tuple[float, str]] = []

    result = updater.stage_update(
        root,
        public_keys=keys.public_keys,
        retries=0,
        progress_cb=lambda percent, message: progress.append((percent, message)),
    )

    assert result["ok"] is True
    assert result["version"] == NEW_VERSION
    assert result["needs_runtime"] is True
    assert result["staged_at"].endswith("Z")

    pending = updater.get_pending(root)
    assert pending is not None
    assert pending["needs_runtime"] is True
    assert pending["runtime_dir"] == ".runtime"
    assert pending["version"] == NEW_VERSION

    staging = root / ".update" / "staging" / NEW_VERSION
    assert (staging / "app" / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    runtime_json = json.loads((staging / ".runtime" / "runtime.json").read_text(encoding="utf-8"))
    assert runtime_json["id"] == RUNTIME_NEW
    assert (staging / ".runtime" / "python" / "python.exe").is_file()
    assert (staging / ".runtime" / "Lib" / "site-packages" / "cryptography" / "keep.txt").is_file()

    downloads = root / ".update" / "downloads" / NEW_VERSION
    assert (downloads / "app-0.3.0.zip").is_file()
    assert (downloads / f"runtime-{RUNTIME_NEW}.zip").is_file()
    assert sha256_file(downloads / f"runtime-{RUNTIME_NEW}.zip") == release["manifest"]["runtime"]["sha256"]

    state = updater.get_state(root)
    assert state["download"]["status"] == "done"
    assert state["download"]["percent"] == 100
    assert state["needs_runtime"] is True
    assert progress[-1] == (100.0, "更新已下载完成")
    assert any("运行环境" in message for _, message in progress)


def test_stage_update_rejects_runtime_id_mismatch(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    app = make_app_zip(serve_dir / "app-0.3.0.zip", NEW_VERSION)
    # The runtime zip says r1 but the manifest declares r2.
    bad_runtime = make_runtime_zip(serve_dir / f"runtime-{RUNTIME_NEW}.zip", RUNTIME_OLD)
    manifest = app_manifest(app, NEW_VERSION, runtime_path=bad_runtime, runtime_id=RUNTIME_NEW)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json", runtime_id=RUNTIME_OLD)

    with pytest.raises(updater.PackageError, match="runtime.json id 与清单不一致"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert "runtime.json id" in state["download"]["error"]


def test_stage_update_rejects_runtime_zip_without_python_exe(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    app = make_app_zip(serve_dir / "app-0.3.0.zip", NEW_VERSION)
    runtime = make_runtime_zip(serve_dir / f"runtime-{RUNTIME_NEW}.zip", RUNTIME_NEW, include_exe=False)
    manifest = app_manifest(app, NEW_VERSION, runtime_path=runtime, runtime_id=RUNTIME_NEW)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json", runtime_id=RUNTIME_OLD)

    with pytest.raises(updater.PackageError, match="缺少 .runtime/python/python.exe"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()


def test_stage_update_runtime_download_failure_cleans_staging(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    # Build both artifacts, but only publish the app zip; runtime download will 404.
    app = make_app_zip(serve_dir / "app-0.3.0.zip", NEW_VERSION)
    hidden_dir = tmp_path / "not-served"
    runtime = make_runtime_zip(hidden_dir / f"runtime-{RUNTIME_NEW}.zip", RUNTIME_NEW)
    manifest = app_manifest(app, NEW_VERSION, runtime_path=runtime, runtime_id=RUNTIME_NEW)
    publish_manifest(serve_dir, manifest, keys.private_key)
    make_check_root(root, manifest_url=f"{static_server(serve_dir)}/manifest.json", runtime_id=RUNTIME_OLD)

    with pytest.raises(updater.DownloadError, match="HTTP 404"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    assert not (root / ".update" / "staging" / f".tmp-{NEW_VERSION}-{os.getpid()}").exists()
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert "HTTP 404" in state["download"]["error"]


def test_stage_update_rejects_tampered_manifest_at_check(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)
    # Flip a byte in the published manifest after signing.
    raw = (serve_dir / "manifest.json").read_bytes()
    (serve_dir / "manifest.json").write_bytes(raw.replace(b"0.3.0", b"0.3.1", 1))

    with pytest.raises(updater.UpdateError, match="签名"):
        updater.stage_update(root, public_keys=keys.public_keys, retries=0)

    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["state"] == "error"
    assert "签名" in state["last_error"]


# ===========================================================================
# 7. apply_staged / rollback / config migration / DB backup / worker guard
# ===========================================================================


def test_apply_staged_app_only_replaces_managed_entries_and_keeps_user_data(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepared = prepare_update(root)
    old_installed = prepared["old_installed"]
    db_backup_dir = root / "data" / "backups"

    result = updater.apply_staged(root)

    assert result["ok"] is True
    assert result["version"] == NEW_VERSION
    assert result["previous_version"] == OLD_VERSION
    assert result["needs_runtime"] is False
    assert result["rollback_available"] is True
    assert result["migrated_config"] == []
    assert result["db_backup"] is None

    # Managed entries were replaced by the staged release.
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    new_files = new_app_files(NEW_VERSION)
    for rel in ("src/rankwatch/__init__.py", "src/rankwatch/app.py", "config/settings.yaml", "config/boards.yaml", "config/taxonomy.yaml", "config/update.json", "README.md", "使用说明.txt", "docs/x.md", "docs/UPDATE.md"):
        assert (root / rel).read_text(encoding="utf-8") == new_files[rel], rel
    assert not (root / "src" / "rankwatch" / "old_only.py").exists()
    assert not (root / "docs" / "old.md").exists()
    assert not (root / "docs" / "guide.md").exists()
    assert "NEW_APP = True" in (root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8")

    # Unmanaged/user data is preserved.
    assert (root / "data" / "foo.txt").read_text(encoding="utf-8") == "unmanaged user file\n"
    assert (root / "data" / "custom" / "bar.txt").read_text(encoding="utf-8") == "nested user file\n"
    assert db_rows(root / "data" / "rankwatch.db") == [(1, "keep my data")]
    assert db_user_version(root / "data" / "rankwatch.db") == 1
    assert not db_backup_dir.exists()
    assert not (root / "bootstrap" / "launcher.py").exists()  # bootstrap is not managed by app zips

    # Untouched runtime because needs_runtime is False and old runtime matches.
    assert json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))["id"] == RUNTIME_OLD
    assert (root / ".runtime" / "marker.txt").read_text(encoding="utf-8") == "old runtime marker\n"
    assert not (root / ".update" / "rollback" / "previous" / ".runtime").exists()

    # No config was customized, so nothing is migrated into data/config.
    assert [p.name for p in (root / "data" / "config").iterdir()] == []

    # installed.json now describes 0.3.0 with the new config hashes.
    installed = updater.get_installed(root)
    assert installed is not None
    assert installed["version"] == NEW_VERSION
    assert installed["previous_version"] == OLD_VERSION
    assert installed["schema"] == 1
    assert installed["bootstrap_version"] == "0.3.0"
    assert installed["runtime_id"] == RUNTIME_OLD
    assert installed["db_schema"] == 1
    assert installed["installed_at"].endswith("Z")
    assert installed["config_hashes"] == config_hashes(root)
    assert installed["config_hashes"] != old_installed["config_hashes"]

    # pending/staging/downloads are cleaned up.
    assert updater.get_pending(root) is None
    assert not (root / ".update" / "pending.json").exists()
    assert not (root / ".update" / "staging" / NEW_VERSION).exists()
    assert not (root / ".update" / "downloads" / NEW_VERSION).exists()

    # State records the successful apply and keeps check metadata.
    state = updater.get_state(root)
    assert state["state"] == "up_to_date"
    assert state["current_version"] == NEW_VERSION
    assert state["latest_version"] == NEW_VERSION
    assert state["update_available"] is False
    assert state["last_error"] is None
    assert state["last_checked_at"] is not None
    assert state["latest_notes"] == f"Shower Rank {NEW_VERSION} 更新说明"
    assert state["download"] == {"status": "idle", "percent": 0, "message": "", "error": None}
    assert state["last_apply"]["ok"] is True
    assert state["last_apply"]["rolled_back"] is False
    assert state["last_apply"]["version"] == NEW_VERSION
    assert state["last_apply"]["error"] is None
    assert state["last_apply"]["at"].endswith("Z")

    # Rollback snapshot exists and holds the old tree.
    rollback_root = root / ".update" / "rollback"
    meta = json.loads((rollback_root / "meta.json").read_text(encoding="utf-8"))
    assert meta["old_version"] == OLD_VERSION
    assert meta["new_version"] == NEW_VERSION
    assert meta["old_installed"] == old_installed
    assert meta["db_backup"] is None
    assert meta["runtime_moved"] is False
    assert meta["migrated_config"] == []
    previous = rollback_root / "previous"
    assert (previous / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert (previous / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8") == OLD_FILES["src/rankwatch/app.py"]
    assert (previous / "src" / "rankwatch" / "old_only.py").read_text(encoding="utf-8") == OLD_FILES["src/rankwatch/old_only.py"]
    assert (previous / "config" / "taxonomy.yaml").read_text(encoding="utf-8") == OLD_FILES["config/taxonomy.yaml"]
    assert not (rollback_root / "failed_new").exists()

    # Applying a second time (nothing pending) must fail loudly.
    with pytest.raises(updater.ApplyError, match="没有待安装的更新"):
        updater.apply_staged(root)


def test_rollback_restores_old_tree_installed_and_state(tmp_path, keys, static_server, prepare_update):
    root = tmp_path / "root"
    prepared = prepare_update(root)
    old_installed = prepared["old_installed"]
    applied = updater.apply_staged(root)
    assert applied["ok"] is True
    new_installed = updater.get_installed(root)
    assert new_installed is not None and new_installed["version"] == NEW_VERSION

    result = updater.rollback(root, reason="test rollback reason")

    assert result == {
        "ok": True,
        "rolled_back": True,
        "version": OLD_VERSION,
        "from_version": NEW_VERSION,
    }

    # Old managed tree is back.
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    for rel, content in OLD_FILES.items():
        assert (root / rel).read_text(encoding="utf-8") == content, rel
    assert "OLD_APP = True" in (root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8")
    assert not (root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8").startswith("# new app")
    assert not (root / "docs" / "x.md").exists()
    assert not (root / "docs" / "UPDATE.md").exists()
    old_update_cfg = json.loads((root / "config" / "update.json").read_text(encoding="utf-8"))
    assert old_update_cfg["manifest_url"] == prepared["url"]

    # User data untouched by rollback.
    assert (root / "data" / "foo.txt").read_text(encoding="utf-8") == "unmanaged user file\n"
    assert (root / "data" / "custom" / "bar.txt").read_text(encoding="utf-8") == "nested user file\n"
    assert db_rows(root / "data" / "rankwatch.db") == [(1, "keep my data")]
    assert json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))["id"] == RUNTIME_OLD
    assert (root / ".runtime" / "marker.txt").read_text(encoding="utf-8") == "old runtime marker\n"

    # installed.json is exactly the snapshot taken before the update.
    assert updater.get_installed(root) == old_installed

    # The failed/rolled-back new tree is kept aside for forensics.
    failed_dir = root / ".update" / "rollback" / "failed_new"
    assert (failed_dir / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    assert (failed_dir / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8") == new_app_files(NEW_VERSION)["src/rankwatch/app.py"]

    # State reflects the rollback.
    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["state"] == "rolled_back"
    assert state["current_version"] == OLD_VERSION
    assert state["update_available"] is False
    assert state["last_error"] is None
    assert state["download"] == {"status": "idle", "percent": 0, "message": "", "error": None}
    assert state["last_apply"]["ok"] is False
    assert state["last_apply"]["rolled_back"] is True
    assert state["last_apply"]["version"] == NEW_VERSION
    assert state["last_apply"]["to_version"] == OLD_VERSION
    assert state["last_apply"]["error"] == "test rollback reason"
    assert state["last_apply"]["at"].endswith("Z")


def test_rollback_without_snapshot_raises_apply_error(tmp_path):
    root = tmp_path / "root"
    make_old_install(root, runtime_id=None)
    with pytest.raises(updater.ApplyError, match="没有可用的回滚快照"):
        updater.rollback(root, reason="nothing to roll back")
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_installed(root) is None or updater.get_installed(root)["version"] == "0.2.0"


def test_apply_migrates_user_modified_configs_into_data_config(tmp_path, keys, static_server, prepare_update):
    root = tmp_path / "root"
    prepared = prepare_update(root)
    old_installed = prepared["old_installed"]
    user_update_cfg = {
        "schema": 1,
        "manifest_url": "https://updates.example.invalid/user-feed/manifest.json",
        "channel": "stable",
        "auto_check": False,
    }
    # User edits two bundled configs after installation; settings/boards stay pristine.
    (root / "config" / "update.json").write_text(
        json.dumps(user_update_cfg, indent=2) + "\n", encoding="utf-8"
    )
    user_taxonomy = OLD_FILES["config/taxonomy.yaml"] + "# user taxonomy tweak\n"
    (root / "config" / "taxonomy.yaml").write_text(user_taxonomy, encoding="utf-8")

    result = updater.apply_staged(root)

    assert result["ok"] is True
    assert set(result["migrated_config"]) == {"config/taxonomy.yaml", "config/update.json"}
    assert len(result["migrated_config"]) == 2

    # User versions land in data/config and survive the config/ replacement.
    assert (root / "data" / "config" / "taxonomy.yaml").read_text(encoding="utf-8") == user_taxonomy
    assert json.loads((root / "data" / "config" / "update.json").read_text(encoding="utf-8")) == user_update_cfg
    assert not (root / "data" / "config" / "settings.yaml").exists()
    assert not (root / "data" / "config" / "boards.yaml").exists()

    # Bundled config/ now contains the release defaults, not the user edits.
    new_files = new_app_files(NEW_VERSION)
    assert (root / "config" / "taxonomy.yaml").read_text(encoding="utf-8") == new_files["config/taxonomy.yaml"]
    assert (root / "config" / "update.json").read_text(encoding="utf-8") == new_files["config/update.json"]
    assert (root / "config" / "settings.yaml").read_text(encoding="utf-8") == new_files["config/settings.yaml"]

    # The user override takes effect after the update: load_update_config merges
    # data/config/update.json on top of the freshly installed bundled config.
    effective = updater.load_update_config(root)
    assert effective["manifest_url"] == user_update_cfg["manifest_url"]
    assert effective["auto_check"] is False
    assert effective["channel"] == "stable"

    # installed.json records hashes of the bundled release configs (not user files).
    installed = updater.get_installed(root)
    assert installed is not None
    assert installed["config_hashes"] == config_hashes(root)
    assert installed["config_hashes"] != old_installed["config_hashes"]
    meta = json.loads((root / ".update" / "rollback" / "meta.json").read_text(encoding="utf-8"))
    assert meta["migrated_config"] == result["migrated_config"]

    # After rollback the user override still lives in data/config and still wins.
    # The restored bundled config/ is the pre-apply tree (which already carried
    # the user's edit), while data/config keeps the migrated override.
    rolled = updater.rollback(root, reason="config migration rollback")
    assert rolled["rolled_back"] is True
    assert (root / "config" / "taxonomy.yaml").read_text(encoding="utf-8") == user_taxonomy
    assert json.loads((root / "config" / "update.json").read_text(encoding="utf-8")) == user_update_cfg
    assert (root / "data" / "config" / "taxonomy.yaml").read_text(encoding="utf-8") == user_taxonomy
    assert updater.load_update_config(root)["manifest_url"] == user_update_cfg["manifest_url"]
    assert updater.get_installed(root) == old_installed


def test_apply_backs_up_preexisting_data_config_override_before_overwriting(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepare_update(root)
    # There is already a user override from an earlier manual copy...
    user_cfg = root / "data" / "config"
    user_cfg.mkdir(parents=True, exist_ok=True)
    (user_cfg / "settings.yaml").write_text("app: shower-rank\nfrom: earlier-override\n", encoding="utf-8")
    # ...and the user edited the bundled config since installation.
    edited = "app: shower-rank\nversion: 0.2.0\nnewer_user_edit: true\n"
    (root / "config" / "settings.yaml").write_text(edited, encoding="utf-8")

    result = updater.apply_staged(root)

    assert result["migrated_config"] == ["config/settings.yaml"]
    # Newer edit wins and stays active.
    assert (user_cfg / "settings.yaml").read_text(encoding="utf-8") == edited
    # The previous data/config override was archived under data/config/.backup.
    backup_dir = user_cfg / ".backup"
    backups = sorted(p for p in backup_dir.iterdir() if p.name.startswith("settings.yaml."))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "app: shower-rank\nfrom: earlier-override\n"
    # Rollback does not delete data/config overrides.
    updater.rollback(root, reason="rollback after config backup")
    assert (user_cfg / "settings.yaml").read_text(encoding="utf-8") == edited
    assert backups[0].is_file()


def test_apply_backs_up_database_on_schema_change_and_rollback_restores_it(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepared = prepare_update(
        root,
        manifest_mutator=lambda m: m.__setitem__("db_schema", 2),
        old_kwargs={"db_user_version": 1},
    )
    db_path = root / "data" / "rankwatch.db"
    old_installed = prepared["old_installed"]

    result = updater.apply_staged(root)

    assert result["ok"] is True
    assert result["db_backup"] is not None
    backup_path = Path(result["db_backup"])
    assert backup_path.is_file()
    assert backup_path.parent == root / "data" / "backups"
    assert backup_path.name.startswith(f"pre-update-{OLD_VERSION}-to-{NEW_VERSION}-")
    assert backup_path.suffix == ".db"
    # The backup is a consistent copy of the pre-update DB (schema 1, original rows).
    assert db_user_version(backup_path) == 1
    assert db_rows(backup_path) == [(1, "keep my data")]
    assert db_user_version(db_path) == 1  # updater itself never runs migrations
    installed = updater.get_installed(root)
    assert installed is not None and installed["db_schema"] == 2
    meta = json.loads((root / ".update" / "rollback" / "meta.json").read_text(encoding="utf-8"))
    assert meta["db_backup"] == str(backup_path)

    # The new app migrates the live DB and adds data (simulated after apply).
    db_exec(db_path, "PRAGMA user_version = 2")
    db_exec(db_path, "INSERT INTO notes (body) VALUES ('added after update')")
    assert db_user_version(db_path) == 2

    rolled = updater.rollback(root, reason="schema upgrade failed")

    assert rolled["ok"] is True and rolled["rolled_back"] is True
    assert db_user_version(db_path) == 1
    assert db_rows(db_path) == [(1, "keep my data")]
    assert backup_path.is_file()  # backup is kept for operators
    assert updater.get_installed(root) == old_installed
    state = updater.get_state(root)
    assert state["last_apply"]["rolled_back"] is True
    assert state["last_apply"]["error"] == "schema upgrade failed"
    assert state["current_version"] == OLD_VERSION


def test_rollback_removes_stale_wal_and_shm_sidecars(tmp_path, keys, static_server, prepare_update):
    """BUG (reported): rollback crashes with PermissionError on a stale/corrupt -wal.

    The SQLite DB is in WAL mode with a leftover/corrupt ``-wal``/``-shm`` pair
    (e.g. after a crash).  ``rollback()`` calls ``worker_alive()`` first, whose
    ``with sqlite3.connect(...) as con:`` does not explicitly close the
    connection; when SQLite raises on the bad WAL the exception traceback keeps
    the connection alive on Windows, holding ``rankwatch.db-wal`` open.
    ``_restore_database_backup`` then calls ``candidate.unlink()`` on that
    locked file and raises PermissionError instead of restoring the DB and
    recording the rollback in state.json.
    """

    root = tmp_path / "root"
    prepare_update(
        root,
        manifest_mutator=lambda m: m.__setitem__("db_schema", 2),
        old_kwargs={"db_user_version": 1},
    )
    db_path = root / "data" / "rankwatch.db"
    result = updater.apply_staged(root)
    assert result["ok"] is True
    backup_path = Path(result["db_backup"])

    # Simulate a WAL-mode database left behind by a crashed process: the live DB
    # is switched to WAL and stale sidecar files are present at rollback time.
    db_exec(db_path, "PRAGMA journal_mode = WAL")
    wal = Path(str(db_path) + "-wal")
    shm = Path(str(db_path) + "-shm")
    wal.write_bytes(b"stale wal content that sqlite cannot recover")
    shm.write_bytes(b"stale shm content")

    rolled = updater.rollback(root, reason="stale wal rollback")

    assert rolled["ok"] is True and rolled["rolled_back"] is True
    assert db_user_version(db_path) == 1
    assert db_rows(db_path) == [(1, "keep my data")]
    assert not wal.exists()
    assert not shm.exists()
    assert backup_path.is_file()
    assert updater.get_state(root)["last_apply"]["rolled_back"] is True


def test_apply_rejects_db_newer_than_manifest(tmp_path, keys, static_server, prepare_update):
    root = tmp_path / "root"
    prepare_update(root, old_kwargs={"db_user_version": 1})
    db_path = root / "data" / "rankwatch.db"
    # Simulate a DB upgraded by some newer app after staging.
    db_exec(db_path, "PRAGMA user_version = 99")

    with pytest.raises(updater.ApplyError, match="数据库 schema 版本"):
        updater.apply_staged(root)

    # Nothing was touched; the pending update is still available.
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert (root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8") == OLD_FILES["src/rankwatch/app.py"]
    assert updater.get_pending(root) is not None
    assert not (root / ".update" / "rollback").exists()
    assert updater.get_state(root)["last_apply"]["ok"] is None


def test_apply_missing_or_stale_staging_is_rejected(tmp_path, keys, static_server, prepare_update):
    root = tmp_path / "root"
    prepared = prepare_update(root)
    shutil.rmtree(root / ".update" / "staging" / NEW_VERSION / "app")

    with pytest.raises(updater.ApplyError, match="暂存的应用目录已丢失"):
        updater.apply_staged(root)
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_pending(root) is not None

    # Re-stage (the server is still up) and then pretend the tree was already updated.
    restaged = updater.stage_update(
        root, public_keys=keys.public_keys, check=prepared["check"], retries=0
    )
    assert restaged["ok"] is True and restaged["version"] == NEW_VERSION
    (root / "VERSION").write_text(NEW_VERSION + "\n", encoding="utf-8")
    with pytest.raises(updater.ApplyError, match="不高于当前版本"):
        updater.apply_staged(root)
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION


def test_apply_rolls_back_automatically_when_swapping_files_fails(
    tmp_path, keys, static_server, prepare_update, monkeypatch
):
    root = tmp_path / "root"
    prepare_update(root)
    real_replace = os.replace
    failed_once = {"done": False}

    def flaky_replace(src, dst, *args, **kwargs):
        if Path(dst) == root / "config" and not failed_once["done"]:
            failed_once["done"] = True
            raise OSError("simulated failure while moving config")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(updater.os, "replace", flaky_replace)

    with pytest.raises(updater.ApplyError, match="已自动回滚"):
        updater.apply_staged(root)

    # In-process recovery restored the previous tree without losing anything.
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    for rel, content in OLD_FILES.items():
        assert (root / rel).read_text(encoding="utf-8") == content, rel
    assert (root / "config" / "update.json").is_file()
    old_cfg = json.loads((root / "config" / "update.json").read_text(encoding="utf-8"))
    assert old_cfg["manifest_url"].startswith("http://127.0.0.1:")
    assert updater.get_installed(root)["version"] == OLD_VERSION
    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["state"] == "rolled_back"
    assert state["last_apply"]["ok"] is False
    assert state["last_apply"]["rolled_back"] is True
    assert "应用更新失败" in state["last_apply"]["error"]
    # The partially installed new tree is kept under failed_new for inspection.
    assert (root / ".update" / "rollback" / "failed_new").is_dir()
    # User data survived.
    assert (root / "data" / "foo.txt").read_text(encoding="utf-8") == "unmanaged user file\n"
    assert db_rows(root / "data" / "rankwatch.db") == [(1, "keep my data")]


def test_worker_guard_blocks_apply_and_rollback_until_worker_is_gone(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepare_update(root)
    set_worker_pid(root, os.getpid())
    assert updater.worker_alive(root) is True

    with pytest.raises(updater.ApplyBlocked, match="刷新任务正在运行"):
        updater.apply_staged(root)
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_pending(root) is not None
    assert not (root / ".update" / "rollback").exists()

    # force=True bypasses the worker guard (explicit, dangerous operator action).
    forced = updater.apply_staged(root, force=True)
    assert forced["ok"] is True and forced["version"] == NEW_VERSION
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION

    # rollback() has no force switch and stays blocked while the worker is alive.
    with pytest.raises(updater.ApplyBlocked, match="刷新任务正在运行"):
        updater.rollback(root, reason="blocked rollback")
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    state = updater.get_state(root)
    assert state["last_apply"]["ok"] is True
    assert state["last_apply"]["rolled_back"] is False

    # Once the worker PID is dead/cleared, rollback proceeds.
    clear_worker_pid(root)
    assert updater.worker_alive(root) is False
    rolled = updater.rollback(root, reason="worker finished")
    assert rolled["rolled_back"] is True
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_state(root)["last_apply"]["error"] == "worker finished"


def test_worker_guard_blocks_with_stale_record_of_dead_pid_not_blocking(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepare_update(root, old_kwargs={"db_worker_pid": dead_pid()})
    assert updater.worker_alive(root) is False
    result = updater.apply_staged(root)
    assert result["ok"] is True and result["version"] == NEW_VERSION


def test_apply_with_runtime_update_moves_and_restores_runtime(
    tmp_path, keys, static_server, prepare_update
):
    root = tmp_path / "root"
    prepared = prepare_update(
        root,
        runtime=True,
        old_runtime_id=RUNTIME_OLD,
        manifest_runtime_id=RUNTIME_NEW,
    )
    assert prepared["check"].needs_runtime is True
    assert prepared["staged"]["needs_runtime"] is True
    old_installed = prepared["old_installed"]

    result = updater.apply_staged(root)

    assert result["ok"] is True
    assert result["needs_runtime"] is True
    assert result["version"] == NEW_VERSION
    new_runtime_json = json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))
    assert new_runtime_json["id"] == RUNTIME_NEW
    assert (root / ".runtime" / "python" / "python.exe").read_bytes() == b"MZ fake runtime python\n"
    assert not (root / ".runtime" / "marker.txt").exists()  # old runtime replaced
    assert (root / ".update" / "rollback" / "previous" / ".runtime" / "runtime.json").is_file()
    installed = updater.get_installed(root)
    assert installed is not None
    assert installed["runtime_id"] == RUNTIME_NEW
    meta = json.loads((root / ".update" / "rollback" / "meta.json").read_text(encoding="utf-8"))
    assert meta["runtime_moved"] is True

    rolled = updater.rollback(root, reason="runtime rollback")

    assert rolled["rolled_back"] is True
    old_runtime_json = json.loads((root / ".runtime" / "runtime.json").read_text(encoding="utf-8"))
    assert old_runtime_json["id"] == RUNTIME_OLD
    assert (root / ".runtime" / "marker.txt").read_text(encoding="utf-8") == "old runtime marker\n"
    assert (root / ".runtime" / "python" / "python.exe").read_bytes() == b"old-runtime-python"
    failed_runtime = json.loads(
        (root / ".update" / "rollback" / "failed_new" / ".runtime" / "runtime.json").read_text(
            encoding="utf-8"
        )
    )
    assert failed_runtime["id"] == RUNTIME_NEW
    assert updater.get_installed(root) == old_installed
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION


def test_apply_update_helper_runs_check_stage_apply(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_old_install(root, update_url=url, runtime_id=None)
    write_old_installed(root)

    result = updater.apply_update(root, public_keys=keys.public_keys)

    assert result["ok"] is True
    assert result["staged"] is True
    assert result["version"] == NEW_VERSION
    assert result["previous_version"] == OLD_VERSION
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["last_apply"]["ok"] is True
    assert state["last_apply"]["rolled_back"] is False
    assert state["current_version"] == NEW_VERSION


def test_apply_update_helper_is_noop_when_up_to_date(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, version=NEW_VERSION, manifest_url=url)

    result = updater.apply_update(root, public_keys=keys.public_keys)

    assert result == {"ok": True, "up_to_date": True, "version": NEW_VERSION}
    assert updater.get_pending(root) is None
    assert updater.get_state(root)["last_apply"]["ok"] is None


def test_restart_request_and_pending_helpers(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert updater.read_restart_request(root) is None
    path = updater.write_restart_request(root, NEW_VERSION)
    assert path == root / ".update" / "restart.request"
    request = updater.read_restart_request(root)
    assert request is not None
    assert request["version"] == NEW_VERSION
    assert request["requested_at"].endswith("Z")
    updater.clear_restart_request(root)
    assert updater.read_restart_request(root) is None
    updater.clear_restart_request(root)  # idempotent

    # pending validation / clearing / discarding
    assert updater.get_pending(root) is None
    (root / ".update").mkdir(parents=True, exist_ok=True)
    (root / ".update" / "pending.json").write_text(json.dumps({"no": "version"}), encoding="utf-8")
    assert updater.get_pending(root) is None
    staging = root / ".update" / "staging" / NEW_VERSION
    downloads = root / ".update" / "downloads" / NEW_VERSION
    staging.mkdir(parents=True)
    downloads.mkdir(parents=True)
    (root / ".update" / "pending.json").write_text(
        json.dumps({"version": NEW_VERSION, "needs_runtime": False}), encoding="utf-8"
    )
    assert updater.get_pending(root) is not None
    updater.discard_pending(root)
    assert updater.get_pending(root) is None
    assert not staging.exists()
    assert not downloads.exists()


# ===========================================================================
# 8. updater_cli.py (subprocess, offline, temp RANKWATCH_HOME)
# ===========================================================================


def _cli_env(root: Path | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in _UPDATE_ENV_VARS:
        env.pop(name, None)
    if root is not None:
        env["RANKWATCH_HOME"] = str(root)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


def run_cli(
    args: list[str],
    root: Path | None = None,
    *,
    extra_env: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        cwd=str(PROJECT_ROOT),
        env=_cli_env(root, extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def write_trusted_keys(tmp_path: Path, keys: Keys) -> Path:
    directory = tmp_path / "trusted-keys"
    directory.mkdir(exist_ok=True)
    (directory / f"{KEY_ID}.pem").write_text(keys.public_pem, encoding="ascii")
    return directory


def test_cli_check_json_without_config_reports_not_configured(tmp_path):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")

    proc = run_cli(["check", "--json"], root=root)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["state"] == "not_configured"
    assert payload["available"] is False
    assert payload["update_available"] is False
    assert payload["current_version"] == OLD_VERSION
    assert payload["latest_version"] is None
    assert payload["notes"] == ""
    assert payload["error"] is None
    assert payload["app_size"] is None
    assert payload["runtime_size"] is None
    assert payload["needs_runtime"] is False
    assert payload["requires_full_package"] is False
    assert payload["channel"] == "stable"
    assert payload["manifest_url"] is None

    # The CLI wrote its state inside the temp root, not the project root.
    state = json.loads((root / ".update" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "not_configured"
    assert state["current_version"] == OLD_VERSION
    assert (root / ".update" / "installed.json").is_file()


def test_cli_check_json_available_with_root_override_and_temp_keys(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    unrelated = tmp_path / "unrelated-home"
    make_check_root(root, manifest_url="")
    _publish_check_manifest(serve_dir, keys, notes="CLI notes", app_size=555, runtime_file=None)
    url = f"{static_server(serve_dir)}/manifest.json"
    keys_dir = write_trusted_keys(tmp_path, keys)

    # RANKWATCH_HOME points elsewhere; --root and --manifest-url win.
    proc = run_cli(
        [
            "--root",
            str(root),
            "check",
            "--json",
            "--manifest-url",
            url,
            "--keys-dir",
            str(keys_dir),
            "--timeout",
            "10",
        ],
        root=unrelated,
    )

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["state"] == "available"
    assert payload["available"] is True
    assert payload["update_available"] is True
    assert payload["current_version"] == OLD_VERSION
    assert payload["latest_version"] == NEW_VERSION
    assert payload["notes"] == "CLI notes"
    assert payload["app_size"] == 555
    assert payload["runtime_size"] is None
    assert payload["needs_runtime"] is False
    assert payload["requires_full_package"] is False
    assert payload["error"] is None
    assert payload["manifest_url"] == url
    state = json.loads((root / ".update" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "available"
    assert state["last_check_ok"] is True
    assert state["update_available"] is True
    assert not (unrelated / ".update").exists()


def test_cli_check_human_output_is_friendly(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")
    proc = run_cli(["check"], root=root)
    assert proc.returncode == 0
    assert "尚未配置更新源" in proc.stdout

    # Configured source and up-to-date local version -> "已是最新版本".
    _publish_check_manifest(serve_dir, keys, version=NEW_VERSION)
    url = f"{static_server(serve_dir)}/manifest.json"
    keys_dir = write_trusted_keys(tmp_path, keys)
    root2 = tmp_path / "root2"
    make_check_root(root2, version=NEW_VERSION, manifest_url=url)
    proc2 = run_cli(["check", "--keys-dir", str(keys_dir)], root=root2)
    assert proc2.returncode == 0, proc2.stderr
    assert "已是最新版本" in proc2.stdout


def test_cli_status_json_reports_state_pending_installed_and_worker(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="", runtime_id=RUNTIME_OLD)
    set_worker_pid(root, os.getpid())
    pending = {"schema": 1, "version": NEW_VERSION, "needs_runtime": False, "staged_at": "2026-01-01T00:00:00Z"}
    (root / ".update").mkdir(parents=True, exist_ok=True)
    (root / ".update" / "pending.json").write_text(json.dumps(pending), encoding="utf-8")
    installed = {"schema": 1, "version": OLD_VERSION, "config_hashes": {}}
    (root / ".update" / "installed.json").write_text(json.dumps(installed), encoding="utf-8")

    proc = run_cli(["status", "--json"], root=root)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert set(payload) == {"state", "pending", "installed", "bootstrap_version", "worker_alive"}
    assert payload["state"]["current_version"] == OLD_VERSION
    assert payload["state"]["state"] == "unknown"
    assert payload["pending"] == pending
    assert payload["installed"] == installed
    assert payload["bootstrap_version"] == "0.3.0"
    assert payload["worker_alive"] is True

    # Human-readable status also works and mentions the pending version.
    human = run_cli(["status"], root=root)
    assert human.returncode == 0, human.stderr
    assert OLD_VERSION in human.stdout
    assert NEW_VERSION in human.stdout


def test_cli_status_json_fresh_root_has_defaults(tmp_path):
    root = tmp_path / "root"
    make_check_root(root, manifest_url="")
    proc = run_cli(["status", "--json"], root=root)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["state"]["state"] == "unknown"
    assert payload["state"]["current_version"] == OLD_VERSION
    assert payload["pending"] is None
    assert payload["installed"] is None
    assert payload["worker_alive"] is False


def test_cli_stage_json_success_then_apply_and_rollback(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    release = build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_old_install(root, update_url=url, runtime_id=RUNTIME_OLD)
    old_installed = write_old_installed(root, runtime_id=RUNTIME_OLD)
    keys_dir = write_trusted_keys(tmp_path, keys)

    staged = run_cli(["stage", "--json", "--keys-dir", str(keys_dir)], root=root)

    assert staged.returncode == 0, staged.stderr
    payload = json.loads(staged.stdout)
    assert payload["ok"] is True
    assert payload["version"] == NEW_VERSION
    assert payload["needs_runtime"] is False
    assert payload["staged_at"].endswith("Z")
    assert "already_staged" not in payload
    pending = updater.get_pending(root)
    assert pending is not None and pending["version"] == NEW_VERSION
    state = updater.get_state(root)
    assert state["download"]["status"] == "done"
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION  # staging never touches live files

    # Worker alive: CLI apply must refuse with a parseable JSON error.
    set_worker_pid(root, os.getpid())
    blocked = run_cli(["apply", "--json"], root=root)
    assert blocked.returncode == 1
    blocked_payload = json.loads(blocked.stdout)
    assert blocked_payload["ok"] is False
    assert "刷新任务正在运行" in blocked_payload["error"]
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_pending(root) is not None

    # After the worker exits, apply succeeds.
    clear_worker_pid(root)
    applied = run_cli(["apply", "--json"], root=root)
    assert applied.returncode == 0, applied.stderr
    applied_payload = json.loads(applied.stdout)
    assert applied_payload["ok"] is True
    assert applied_payload["version"] == NEW_VERSION
    assert applied_payload["previous_version"] == OLD_VERSION
    assert applied_payload["rollback_available"] is True
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION
    assert (root / "src" / "rankwatch" / "app.py").read_text(encoding="utf-8") == new_app_files(NEW_VERSION)["src/rankwatch/app.py"]
    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["last_apply"]["ok"] is True
    assert state["last_apply"]["version"] == NEW_VERSION

    # Worker alive again: rollback is refused.
    set_worker_pid(root, os.getpid())
    blocked_rb = run_cli(["rollback", "--json", "--reason", "cli rollback"], root=root)
    assert blocked_rb.returncode == 1
    blocked_rb_payload = json.loads(blocked_rb.stdout)
    assert blocked_rb_payload["ok"] is False
    assert "刷新任务正在运行" in blocked_rb_payload["error"]
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == NEW_VERSION

    clear_worker_pid(root)
    rolled = run_cli(["rollback", "--json", "--reason", "cli rollback"], root=root)
    assert rolled.returncode == 0, rolled.stderr
    rolled_payload = json.loads(rolled.stdout)
    assert rolled_payload["ok"] is True
    assert rolled_payload["rolled_back"] is True
    assert rolled_payload["version"] == OLD_VERSION
    assert rolled_payload["from_version"] == NEW_VERSION
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == OLD_VERSION
    assert updater.get_installed(root) == old_installed
    state = updater.get_state(root)
    assert state["state"] == "rolled_back"
    assert state["last_apply"]["rolled_back"] is True
    assert state["last_apply"]["error"] == "cli rollback"


def test_cli_stage_json_failure_is_parseable_and_writes_error_state(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(
        serve_dir,
        keys,
        manifest_mutator=lambda m: m["app"].__setitem__("sha256", "0" * 64),
    )
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)
    keys_dir = write_trusted_keys(tmp_path, keys)

    proc = run_cli(["stage", "--json", "--keys-dir", str(keys_dir)], root=root)

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert "SHA-256" in payload["error"]
    assert updater.get_pending(root) is None
    state = updater.get_state(root)
    assert state["download"]["status"] == "error"
    assert "SHA-256" in state["download"]["error"]


def test_cli_apply_and_rollback_json_failures_are_parseable(tmp_path):
    root = tmp_path / "root"
    make_old_install(root, runtime_id=None)

    # No pending update -> apply exits 1 with JSON.
    apply_proc = run_cli(["apply", "--json"], root=root)
    assert apply_proc.returncode == 1
    apply_payload = json.loads(apply_proc.stdout)
    assert apply_payload["ok"] is False
    assert "没有待安装的更新" in apply_payload["error"]

    # No rollback snapshot -> rollback exits 1 with JSON.
    rollback_proc = run_cli(["rollback", "--json"], root=root)
    assert rollback_proc.returncode == 1
    rollback_payload = json.loads(rollback_proc.stdout)
    assert rollback_payload["ok"] is False
    assert "没有可用的回滚快照" in rollback_payload["error"]


def test_cli_stage_human_output_and_apply_human_output(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    build_release(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_old_install(root, update_url=url, runtime_id=None)
    keys_dir = write_trusted_keys(tmp_path, keys)

    staged = run_cli(["stage", "--keys-dir", str(keys_dir)], root=root)
    assert staged.returncode == 0, staged.stderr
    assert "已下载并校验更新" in staged.stdout and NEW_VERSION in staged.stdout

    applied = run_cli(["apply"], root=root)
    assert applied.returncode == 0, applied.stderr
    assert "已安装更新" in applied.stdout and NEW_VERSION in applied.stdout


def test_cli_check_reports_signature_error_as_state_not_crash(serve_dir, keys, static_server, tmp_path):
    root = tmp_path / "root"
    _publish_check_manifest(serve_dir, keys)
    url = f"{static_server(serve_dir)}/manifest.json"
    make_check_root(root, manifest_url=url)
    # Trust a different key than the one that signed the manifest.
    other = Keys()
    keys_dir = write_trusted_keys(tmp_path, other)

    proc = run_cli(["check", "--json", "--keys-dir", str(keys_dir)], root=root)

    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["state"] == "error"
    assert payload["available"] is False
    assert payload["error"] is not None and "签名" in payload["error"]
