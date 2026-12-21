"""配置与路径：读取 config/boards.yaml、config/settings.yaml，解析本机数据目录。

所有业务规则（时区、回看窗口、重试次数、TTL）都来自配置；代码里不写死类目
或榜单名次。四个榜单的显示名、类目节点和 URL 只在 YAML 中维护。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BoardConfig:
    """一个榜单（类目 × 榜单类型）。"""

    id: str
    category_node: str
    category_key: str
    category_name: str
    board_type: Literal["bestsellers", "new_releases"]
    board_label: str
    display_name: str
    page_url: str
    expected_pages: int = 2
    expected_items: int = 100

    @property
    def is_new_releases(self) -> bool:
        return self.board_type == "new_releases"

    @property
    def is_bestsellers(self) -> bool:
        return self.board_type == "bestsellers"

    def page_url_for(self, page_no: int) -> str:
        """稳定 URL：保留原路径/参数，只替换 pg；page_no 从 1 开始。"""
        parts = urlsplit(self.page_url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "pg"]
        query.append(("pg", str(page_no)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


@dataclass(frozen=True)
class RefreshConfig:
    concurrency: int = 1
    board_retries: int = 2
    product_retries: int = 2
    board_min_interval_ms: int = 1500
    product_min_interval_ms: int = 1000
    retry_backoff_base_ms: int = 800
    retry_backoff_max_ms: int = 5000
    http_timeout_s: float = 30.0
    stop_on_captcha: bool = True


@dataclass(frozen=True)
class WeeklyConfig:
    lookback_days: int = 28
    history_min_days: int = 21
    prev_week_min_days: int = 4


@dataclass(frozen=True)
class RetentionConfig:
    board_raw_keep_all: bool = True
    product_raw_days: int = 14
    keep_failed_raw: bool = True
    backup_keep: int = 7


@dataclass(frozen=True)
class Settings:
    marketplace: str
    report_tz: str
    locale: str
    currency: str
    refresh: RefreshConfig
    weekly: WeeklyConfig
    retention: RetentionConfig
    boards: tuple[BoardConfig, ...]
    default_board: str

    def board(self, board_id: str) -> BoardConfig:
        for b in self.boards:
            if b.id == board_id:
                return b
        raise KeyError(f"未知榜单: {board_id}")

    def board_by_category(self, category_key: str) -> list[BoardConfig]:
        return [b for b in self.boards if b.category_key == category_key]


@dataclass(frozen=True)
class AppPaths:
    root: Path
    config_dir: Path
    data_dir: Path
    db_path: Path
    raw_dir: Path
    backups_dir: Path
    logs_dir: Path
    exports_dir: Path
    taxonomy_file: Path

    def ensure_dirs(self) -> None:
        for directory in (self.data_dir, self.raw_dir, self.backups_dir, self.logs_dir, self.exports_dir):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def data_dir_relative(self) -> str:
        try:
            return str(self.data_dir.relative_to(self.root))
        except ValueError:
            return str(self.data_dir)


def resolve_paths(
    root: str | Path | None = None,
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> AppPaths:
    """解析路径。优先级：显式参数 > 环境变量 > 项目默认。

    测试可以只传 data_dir/db_path 指向临时目录，配置仍从项目根 config/ 读取。
    """
    root_value = root if root is not None else os.environ.get("RANKWATCH_HOME") or PROJECT_ROOT
    rootp = Path(root_value).expanduser().resolve()
    data_value = data_dir if data_dir is not None else os.environ.get("RANKWATCH_DATA_DIR")
    datap = Path(data_value).expanduser().resolve() if data_value else (rootp / "data").resolve()
    db_value = db_path if db_path is not None else os.environ.get("RANKWATCH_DB")
    dbp = Path(db_value).expanduser().resolve() if db_value else (datap / "rankwatch.db").resolve()
    return AppPaths(
        root=rootp,
        config_dir=rootp / "config",
        data_dir=datap,
        db_path=dbp,
        raw_dir=datap / "raw",
        backups_dir=datap / "backups",
        logs_dir=datap / "logs",
        exports_dir=datap / "exports",
        taxonomy_file=rootp / "config" / "taxonomy.yaml",
    )


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"找不到配置文件: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是 mapping: {path}")
    return data


def load_settings(root: str | Path | None = None) -> Settings:
    """读取项目配置并校验明显错误。"""
    rootp = Path(root).expanduser().resolve() if root is not None else PROJECT_ROOT
    s = _load_yaml(rootp / "config" / "settings.yaml")
    bdoc = _load_yaml(rootp / "config" / "boards.yaml")
    raw_boards = bdoc.get("boards") or []
    if not raw_boards:
        raise ValueError("boards.yaml 未定义任何榜单")

    boards: list[BoardConfig] = []
    for item in raw_boards:
        board_type = str(item["board_type"])
        if board_type not in {"bestsellers", "new_releases"}:
            raise ValueError(f"不支持的 board_type: {board_type}")
        boards.append(
            BoardConfig(
                id=str(item["id"]),
                category_node=str(item["category_node"]),
                category_key=str(item.get("category_key", item["category_node"])),
                category_name=str(item.get("category_name", item["category_node"])),
                board_type=board_type,  # type: ignore[arg-type]
                board_label=str(item.get("board_label", "热销榜" if board_type == "bestsellers" else "新品榜")),
                display_name=str(item.get("display_name", item["id"])),
                page_url=str(item["page_url"]),
                expected_pages=int(item.get("expected_pages", 2)),
                expected_items=int(item.get("expected_items", 100)),
            )
        )
    ids = [b.id for b in boards]
    if len(ids) != len(set(ids)):
        raise ValueError("boards.yaml 中存在重复的榜单 id")

    r = s.get("refresh") or {}
    w = s.get("weekly") or {}
    t = s.get("retention") or {}
    refresh = RefreshConfig(
        concurrency=int(r.get("concurrency", 1)),
        board_retries=int(r.get("board_retries", 2)),
        product_retries=int(r.get("product_retries", 2)),
        board_min_interval_ms=int(r.get("board_min_interval_ms", 1500)),
        product_min_interval_ms=int(r.get("product_min_interval_ms", 1000)),
        retry_backoff_base_ms=int(r.get("retry_backoff_base_ms", 800)),
        retry_backoff_max_ms=int(r.get("retry_backoff_max_ms", 5000)),
        http_timeout_s=float(r.get("http_timeout_s", 30)),
        stop_on_captcha=_bool(r.get("stop_on_captcha"), True),
    )
    weekly = WeeklyConfig(
        lookback_days=int(w.get("lookback_days", 28)),
        history_min_days=int(w.get("history_min_days", 21)),
        prev_week_min_days=int(w.get("prev_week_min_days", 4)),
    )
    retention = RetentionConfig(
        board_raw_keep_all=_bool(t.get("board_raw_keep_all"), True),
        product_raw_days=int(t.get("product_raw_days", 14)),
        keep_failed_raw=_bool(t.get("keep_failed_raw"), True),
        backup_keep=int(t.get("backup_keep", 7)),
    )
    default_board = str(bdoc.get("default_board") or boards[0].id)
    if default_board not in ids:
        raise ValueError(f"default_board 不在 boards.yaml 中: {default_board}")
    return Settings(
        marketplace=str(s.get("marketplace", "US")),
        report_tz=str(s.get("report_tz", "Asia/Shanghai")),
        locale=str(s.get("locale", "en_US")),
        currency=str(s.get("currency", "USD")),
        refresh=refresh,
        weekly=weekly,
        retention=retention,
        boards=tuple(boards),
        default_board=default_board,
    )
