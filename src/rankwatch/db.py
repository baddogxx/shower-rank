"""SQLite 连接、schema、事务与备份。

实现选择：标准库 sqlite3（WAL 模式），不引入 ORM/迁移框架；数据库只是本地
单用户文件，便于复制备份。v0.2 文档中的 13 张表在此落地，字段为实际实现口径。
"""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .config import AppPaths
from .timeutil import utc_now


SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    asin TEXT PRIMARY KEY CHECK (length(asin) = 10),
    title TEXT,
    brand TEXT,
    image_url TEXT,
    first_seen_at TEXT NOT NULL,
    first_seen_board_id TEXT,
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS competitor_pool (
    asin TEXT PRIMARY KEY REFERENCES products(asin) ON DELETE CASCADE,
    added_at TEXT NOT NULL,
    removed_at TEXT,
    note TEXT,
    added_mode TEXT NOT NULL DEFAULT 'manual' CHECK (added_mode IN ('manual', 'candidate'))
);
CREATE INDEX IF NOT EXISTS idx_pool_active ON competitor_pool(removed_at);

CREATE TABLE IF NOT EXISTS refresh_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    published_at TEXT,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'failed', 'published', 'interrupted')),
    trigger_kind TEXT NOT NULL DEFAULT 'manual',
    error_summary TEXT,
    coverage_status TEXT,
    coverage_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_status ON refresh_runs(status, id);
CREATE INDEX IF NOT EXISTS idx_runs_date ON refresh_runs(report_date, id);

CREATE TABLE IF NOT EXISTS refresh_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES refresh_runs(id) ON DELETE CASCADE,
    target_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('board', 'pool_asin', 'candidate_profile')),
    board_id TEXT,
    asin TEXT,
    required INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'ok', 'failed', 'skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (run_id, target_key)
);
CREATE INDEX IF NOT EXISTS idx_targets_run_status ON refresh_targets(run_id, status);

CREATE TABLE IF NOT EXISTS raw_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES refresh_runs(id) ON DELETE CASCADE,
    fetched_at TEXT NOT NULL,
    source_url TEXT NOT NULL,
    page_type TEXT NOT NULL CHECK (page_type IN ('board', 'product')),
    board_id TEXT,
    asin TEXT,
    page_no INTEGER,
    http_status INTEGER,
    content_type TEXT,
    body BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    fetch_source TEXT NOT NULL DEFAULT 'http',
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_raw_run_board ON raw_pages(run_id, board_id, page_no);
CREATE INDEX IF NOT EXISTS idx_raw_run_asin ON raw_pages(run_id, asin);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES refresh_runs(id) ON DELETE CASCADE,
    board_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    report_date TEXT NOT NULL,
    pages_ok INTEGER NOT NULL,
    items_valid INTEGER NOT NULL,
    parser_version TEXT NOT NULL,
    field_coverage_json TEXT,
    warnings_json TEXT,
    UNIQUE (run_id, board_id)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_board_date ON snapshots(board_id, report_date, id);
CREATE INDEX IF NOT EXISTS idx_snapshots_date ON snapshots(report_date, id);

CREATE TABLE IF NOT EXISTS rank_observations (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    asin TEXT NOT NULL,
    rank_no INTEGER NOT NULL CHECK (rank_no >= 1),
    title TEXT,
    card_price_minor INTEGER,
    card_price_display TEXT,
    rating REAL,
    ratings_count INTEGER,
    is_sponsored INTEGER NOT NULL DEFAULT 0,
    badge TEXT,
    image_url TEXT,
    PRIMARY KEY (snapshot_id, asin),
    UNIQUE (snapshot_id, rank_no)
);
CREATE INDEX IF NOT EXISTS idx_rank_asin ON rank_observations(asin);

CREATE TABLE IF NOT EXISTS product_profiles (
    asin TEXT PRIMARY KEY REFERENCES products(asin) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'ok', 'terminal', 'failed')),
    title TEXT,
    brand TEXT,
    outcome TEXT,
    seller_store_id TEXT,
    seller_store_name TEXT,
    brand_store_id TEXT,
    brand_store_name TEXT,
    price_minor INTEGER,
    promo_text TEXT,
    rating REAL,
    ratings_count INTEGER,
    in_stock INTEGER,
    bsr_json TEXT,
    last_error TEXT,
    last_attempt_at TEXT,
    last_ok_at TEXT,
    last_run_id INTEGER REFERENCES refresh_runs(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_profile_status ON product_profiles(status);

CREATE TABLE IF NOT EXISTS product_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES refresh_runs(id) ON DELETE CASCADE,
    asin TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    report_date TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'unavailable', 'not_found')),
    title TEXT,
    brand TEXT,
    price_minor INTEGER,
    currency TEXT,
    promo_text TEXT,
    rating REAL,
    ratings_count INTEGER,
    in_stock INTEGER,
    seller_store_id TEXT,
    seller_store_name TEXT,
    brand_store_id TEXT,
    brand_store_name TEXT,
    bsr_json TEXT,
    parser_version TEXT,
    raw_page_id INTEGER REFERENCES raw_pages(id) ON DELETE SET NULL,
    warnings_json TEXT,
    UNIQUE (run_id, asin)
);
CREATE INDEX IF NOT EXISTS idx_pobs_asin_date ON product_observations(asin, report_date);
CREATE INDEX IF NOT EXISTS idx_pobs_run ON product_observations(run_id);

CREATE TABLE IF NOT EXISTS product_labels (
    asin TEXT NOT NULL REFERENCES products(asin) ON DELETE CASCADE,
    taxonomy_version TEXT NOT NULL,
    dimension TEXT NOT NULL CHECK (dimension IN ('form', 'material', 'style', 'features', 'size')),
    label TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0,
    method TEXT NOT NULL DEFAULT 'rule',
    evidence_json TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (asin, taxonomy_version, dimension, label)
);
CREATE INDEX IF NOT EXISTS idx_labels_dim ON product_labels(taxonomy_version, dimension, label);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开连接并设置 pragma。调用方负责 init_db 和 close。"""
    target = str(db_path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        # :memory: 或只读文件系统；WAL 不可用不阻止基本运行
        pass
    return conn


def get_schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(db_path: str | Path) -> None:
    """建表（幂等）。已有更高版本 schema 时拒绝运行。"""
    conn = connect(db_path)
    try:
        version = get_schema_version(conn)
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"数据库 schema 版本 {version} 高于程序支持的 {SCHEMA_VERSION}，请升级程序或恢复旧备份"
            )
        if version == 0:
            conn.executescript(SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version == SCHEMA_VERSION:
            # 补齐可能缺失的表/索引（IF NOT EXISTS）
            conn.executescript(SCHEMA_SQL)
        else:
            raise RuntimeError(f"不支持的数据库 schema 版本: {version}")
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：BEGIN IMMEDIATE，异常自动回滚。不可嵌套。"""
    if conn.in_transaction:
        raise RuntimeError("transaction() 不可嵌套；外层事务已开启")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def backup_database(paths: AppPaths, *, keep: int | None = None) -> Path | None:
    """使用 SQLite 在线备份 API 生成一致性快照；返回备份路径。

    若数据库尚未创建或没有任何表，返回 None。keep=None 时读取 settings 中的
    backup_keep（调用方传入即可；这里只负责保留最新 N 份）。
    """
    if not Path(paths.db_path).exists():
        return None
    paths.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%d-%H%M%S")
    dest = paths.backups_dir / f"rankwatch-{stamp}.db"
    src = sqlite3.connect(str(paths.db_path), timeout=30.0)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    if keep is not None and keep >= 1:
        backups = sorted(paths.backups_dir.glob("rankwatch-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
    return dest


def db_size_bytes(db_path: str | Path) -> int:
    p = Path(db_path)
    if not p.exists():
        return 0
    total = p.stat().st_size
    for suffix in ("-wal", "-shm"):
        extra = Path(str(p) + suffix)
        if extra.exists():
            total += extra.stat().st_size
    return total
