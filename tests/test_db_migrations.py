"""v0.3.0 顺序迁移框架测试：初始 schema、幂等、旧库升级、高版本拒绝、原子性与未来迁移。

约束：v0.3.0 不新增业务表、不改变现有列，``SCHEMA_VERSION`` 仍为 1；本文件只验证
迁移框架本身（顺序应用、每步事务、user_version 推进、失败回滚、列表校验）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from rankwatch import db as db_module  # noqa: E402
from rankwatch.db import (  # noqa: E402
    MIGRATIONS,
    SCHEMA_VERSION,
    Migration,
    connect,
    get_schema_version,
    init_db,
)

EXPECTED_TABLES = {
    "app_state",
    "products",
    "competitor_pool",
    "refresh_runs",
    "refresh_targets",
    "raw_pages",
    "snapshots",
    "rank_observations",
    "product_profiles",
    "product_observations",
    "product_labels",
}


def _raw_connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _schema_version(path: Path) -> int:
    conn = _raw_connect(path)
    try:
        return get_schema_version(conn)
    finally:
        conn.close()


def _tables(path: Path) -> set[str]:
    conn = _raw_connect(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row["name"]) for row in rows}
    finally:
        conn.close()


def _indexes(path: Path) -> set[str]:
    conn = _raw_connect(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row["name"]) for row in rows}
    finally:
        conn.close()


def _seed_product(path: Path, asin: str = "B000000001", title: str = "Waffle Curtain") -> None:
    conn = _raw_connect(path)
    try:
        conn.execute(
            "INSERT INTO products(asin, title, first_seen_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (asin, title, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ 版本与列表
class TestMigrationList:
    def test_schema_version_stays_one(self) -> None:
        # v0.3.0 是兼容性更新：不新增表/列，只引入迁移框架，版本仍为 1。
        assert SCHEMA_VERSION == 1

    def test_migrations_cover_supported_versions_in_order(self) -> None:
        assert isinstance(MIGRATIONS, tuple)
        assert [m.version for m in MIGRATIONS] == list(range(1, SCHEMA_VERSION + 1))
        assert all(isinstance(m, Migration) for m in MIGRATIONS)
        assert all(m.name and callable(m.apply) for m in MIGRATIONS)
        assert len({m.name for m in MIGRATIONS}) == len(MIGRATIONS)

    def test_initial_migration_is_attached_to_version_one(self) -> None:
        first = MIGRATIONS[0]
        assert first.version == 1
        assert first.name == "initial_schema"


# ------------------------------------------------------------------ 初始化/幂等
class TestInitDb:
    def test_fresh_db_creates_full_schema_and_sets_user_version(self, tmp_path: Path) -> None:
        path = tmp_path / "fresh.db"
        assert not path.exists()

        init_db(path)

        assert path.exists()
        assert _schema_version(path) == SCHEMA_VERSION
        assert _tables(path) == EXPECTED_TABLES
        # 关键索引随初始 schema 一起创建
        assert {"idx_labels_dim", "idx_pool_active", "idx_snapshots_board_date"} <= _indexes(path)

    def test_init_db_is_idempotent_and_preserves_data(self, tmp_path: Path) -> None:
        path = tmp_path / "idem.db"
        init_db(path)
        _seed_product(path)
        conn = _raw_connect(path)
        conn.execute("INSERT INTO app_state(key, value) VALUES ('k', 'v')")
        conn.commit()
        conn.close()
        tables_before, indexes_before = _tables(path), _indexes(path)

        init_db(path)
        init_db(path)
        init_db(path)

        assert _schema_version(path) == SCHEMA_VERSION
        assert _tables(path) == tables_before == EXPECTED_TABLES
        assert _indexes(path) == indexes_before
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT title FROM products WHERE asin = 'B000000001'").fetchone()["title"] == "Waffle Curtain"
            assert conn.execute("SELECT value FROM app_state WHERE key = 'k'").fetchone()["value"] == "v"
        finally:
            conn.close()

    def test_existing_version_zero_database_is_upgraded_in_place(self, tmp_path: Path) -> None:
        """旧库（user_version=0，已有部分旧表/数据）升级：保留数据并补全 schema。"""
        path = tmp_path / "legacy.db"
        conn = _raw_connect(path)
        conn.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO app_state(key, value) VALUES ('worker_pid', '1234')")
        conn.commit()
        assert get_schema_version(conn) == 0
        conn.close()

        init_db(path)

        assert _schema_version(path) == SCHEMA_VERSION
        assert _tables(path) == EXPECTED_TABLES
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT value FROM app_state WHERE key = 'worker_pid'").fetchone()["value"] == "1234"
        finally:
            conn.close()

    def test_missing_table_is_repaired_when_already_current(self, tmp_path: Path) -> None:
        """已是最新版本时重放幂等 DDL：缺失的表/索引会被补回，数据不动。"""
        path = tmp_path / "repair.db"
        init_db(path)
        _seed_product(path)
        conn = _raw_connect(path)
        conn.execute("DROP TABLE product_labels")
        conn.commit()
        conn.close()
        assert "product_labels" not in _tables(path)

        init_db(path)

        assert _tables(path) == EXPECTED_TABLES
        assert "idx_labels_dim" in _indexes(path)
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
            assert get_schema_version(conn) == SCHEMA_VERSION
        finally:
            conn.close()


# ------------------------------------------------------------------ 高版本拒绝
class TestHigherVersionRejected:
    def test_newer_database_is_rejected_and_untouched(self, tmp_path: Path) -> None:
        path = tmp_path / "future.db"
        init_db(path)
        _seed_product(path)
        future_version = SCHEMA_VERSION + 1
        conn = _raw_connect(path)
        conn.execute(f"PRAGMA user_version = {future_version}")
        conn.commit()
        conn.close()

        with pytest.raises(RuntimeError, match="高于程序支持") as excinfo:
            init_db(path)

        assert str(future_version) in str(excinfo.value)
        assert str(SCHEMA_VERSION) in str(excinfo.value)
        # 拒绝运行且不降级版本、不丢数据
        conn = _raw_connect(path)
        try:
            assert get_schema_version(conn) == future_version
            assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        finally:
            conn.close()

    def test_newer_empty_database_is_rejected_without_creating_tables(self, tmp_path: Path) -> None:
        path = tmp_path / "future-empty.db"
        conn = _raw_connect(path)
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()

        with pytest.raises(RuntimeError, match="高于程序支持"):
            init_db(path)

        assert _tables(path) == set()
        assert _schema_version(path) == 99


# ------------------------------------------------------------------ 迁移框架行为
class TestMigrationFramework:
    def test_future_migrations_run_in_order_only_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "future-migrations.db"
        init_db(path)  # 真实 v1
        _seed_product(path)
        applied: list[int] = []

        def make_migration(version: int, table: str, log: list[int]) -> Migration:
            def apply(conn: sqlite3.Connection) -> None:
                log.append(version)
                conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, note TEXT)")

            return Migration(version=version, name=f"add_{table}", apply=apply)

        fake = (
            MIGRATIONS[0],
            make_migration(2, "m2_alpha", applied),
            make_migration(3, "m3_beta", applied),
        )
        monkeypatch.setattr(db_module, "MIGRATIONS", fake)
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 3)

        init_db(path)
        assert applied == [2, 3]
        assert _schema_version(path) == 3
        assert {"m2_alpha", "m3_beta"} <= _tables(path)

        # 再次 init：迁移不重复执行，数据保留
        init_db(path)
        assert applied == [2, 3]
        assert _schema_version(path) == 3

    def test_migration_applies_starting_from_current_version(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """数据库已在 v1 时只执行 v2 起的迁移，不重跑 v1。"""
        path = tmp_path / "resume.db"
        init_db(path)
        _seed_product(path)
        applied: list[int] = []

        def m2(conn: sqlite3.Connection) -> None:
            applied.append(2)
            conn.execute("CREATE TABLE m2_tbl (id INTEGER PRIMARY KEY)")

        def m3(conn: sqlite3.Connection) -> None:
            applied.append(3)
            conn.execute("CREATE TABLE m3_tbl (id INTEGER PRIMARY KEY)")

        fake = (
            # v1 的 apply 换成“一跑就炸”，证明不会重跑已完成的迁移
            Migration(1, "initial_schema", lambda conn: (_ for _ in ()).throw(AssertionError("v1 不应重跑"))),
            Migration(2, "m2", m2),
            Migration(3, "m3", m3),
        )
        monkeypatch.setattr(db_module, "MIGRATIONS", fake)
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 3)

        init_db(path)

        assert applied == [2, 3]
        assert _schema_version(path) == 3
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        finally:
            conn.close()

    def test_failed_migration_rolls_back_only_its_own_step(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "rollback.db"
        init_db(path)  # 真实 v1
        _seed_product(path)

        def m2_ok(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE m2_tbl (id INTEGER PRIMARY KEY, note TEXT)")
            conn.execute("INSERT INTO m2_tbl(note) VALUES ('kept')")

        def m3_broken(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE m3_tbl (id INTEGER PRIMARY KEY)")
            raise RuntimeError("migration 3 boom")

        fake = (MIGRATIONS[0], Migration(2, "m2", m2_ok), Migration(3, "m3", m3_broken))
        monkeypatch.setattr(db_module, "MIGRATIONS", fake)
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 3)

        with pytest.raises(RuntimeError, match="migration 3 boom"):
            init_db(path)

        # v2 已提交；v3 的 DDL 整体回滚，user_version 停在 2
        assert _schema_version(path) == 2
        tables = _tables(path)
        assert "m2_tbl" in tables
        assert "m3_tbl" not in tables
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT note FROM m2_tbl").fetchone()["note"] == "kept"
            assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1
        finally:
            conn.close()

        # 修复 v3 后重跑：只执行 v3，之前的迁移/数据不重复、不丢失
        rerun: list[int] = []

        def m3_fixed(conn: sqlite3.Connection) -> None:
            rerun.append(3)
            conn.execute("CREATE TABLE m3_tbl (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO m3_tbl DEFAULT VALUES")

        monkeypatch.setattr(
            db_module,
            "MIGRATIONS",
            (MIGRATIONS[0], Migration(2, "m2", m2_ok), Migration(3, "m3", m3_fixed)),
        )
        init_db(path)

        assert rerun == [3]
        assert _schema_version(path) == 3
        assert {"m2_tbl", "m3_tbl"} <= _tables(path)
        conn = _raw_connect(path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM m2_tbl").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM m3_tbl").fetchone()[0] == 1
        finally:
            conn.close()

    def test_migration_list_mismatch_with_schema_version_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "bad-list.db"
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 2)

        # 提升了 SCHEMA_VERSION 却没追加迁移 → 报错而不是悄悄停在 v1
        with pytest.raises(RuntimeError, match="迁移列表与 SCHEMA_VERSION 不一致"):
            init_db(path)
        assert _tables(path) == set()

        # 版本有缺口（1, 3）同样拒绝
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 3)
        monkeypatch.setattr(
            db_module,
            "MIGRATIONS",
            (
                MIGRATIONS[0],
                Migration(3, "gap", lambda conn: conn.execute("CREATE TABLE gap_tbl (id INTEGER)")),
            ),
        )
        with pytest.raises(RuntimeError, match="迁移列表与 SCHEMA_VERSION 不一致"):
            init_db(path)
        assert _tables(path) == set()

    def test_duplicate_migration_names_are_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "dup-names.db"
        monkeypatch.setattr(
            db_module,
            "MIGRATIONS",
            (
                MIGRATIONS[0],
                Migration(2, "initial_schema", lambda conn: None),
            ),
        )
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 2)

        with pytest.raises(RuntimeError, match="迁移名称必须非空且唯一"):
            init_db(path)
        assert _tables(path) == set()

    def test_upgraded_database_opens_normally_through_connect(self, tmp_path: Path) -> None:
        """升级后的库通过常规 connect() 打开：外键/行工厂/WAL 正常，可跨连接读写。"""
        path = tmp_path / "upgraded.db"
        init_db(path)
        conn = connect(path)
        try:
            assert get_schema_version(conn) == SCHEMA_VERSION
            conn.execute(
                "INSERT INTO products(asin, title, first_seen_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("B000000009", "Linen Curtain", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
            assert conn.execute("SELECT title FROM products WHERE asin = 'B000000009'").fetchone()["title"] == "Linen Curtain"
        finally:
            conn.close()
