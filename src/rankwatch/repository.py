"""数据访问层：所有 SQL 集中在这里，表结构见 db.py。

约定：
- 时间戳全部是 UTC ISO 字符串；report_date 是报告时区的 YYYY-MM-DD。
- 发布前的 run 数据可以先落库（便于继续本轮），但所有对外查询只认
  refresh_runs.status = 'published' 且 app_state.published_run_id 指向的运行。
- 复合写操作使用 transaction()；不要在已开启事务中再调用会自行开事务的方法。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable

from .db import transaction
from .timeutil import utc_now_iso


LABEL_DIMENSIONS = ("form", "material", "style", "features", "size")
SINGLE_CHOICE_DIMENSIONS = {"form", "material", "size"}
KNOWN_TARGET_KINDS = {"board", "pool_asin", "candidate_profile"}


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data: dict[str, Any] = {}
    for key in row.keys():
        value = row[key]
        if key.endswith("_json") and isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                pass
        data[key] = value
    return data


def _rows_dict(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_row_dict(row) for row in rows]  # type: ignore[misc]


class Repository:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ------------------------------------------------------------------ state
    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO app_state(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_published_run_id(self) -> int | None:
        raw = self.get_state("published_run_id")
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    # --------------------------------------------------------------- products
    def ensure_product(
        self,
        asin: str,
        *,
        title: str | None = None,
        brand: str | None = None,
        image_url: str | None = None,
        first_seen_board_id: str | None = None,
        first_seen_at: str | None = None,
        last_seen_at: str | None = None,
    ) -> None:
        now = utc_now_iso()
        seen = first_seen_at or now
        self.conn.execute(
            """
            INSERT INTO products(
                asin, title, brand, image_url, first_seen_at, first_seen_board_id,
                last_seen_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asin) DO UPDATE SET
                title = COALESCE(excluded.title, products.title),
                brand = COALESCE(excluded.brand, products.brand),
                image_url = COALESCE(excluded.image_url, products.image_url),
                first_seen_board_id = COALESCE(products.first_seen_board_id, excluded.first_seen_board_id),
                last_seen_at = CASE
                    WHEN excluded.last_seen_at IS NOT NULL
                         AND (products.last_seen_at IS NULL OR excluded.last_seen_at > products.last_seen_at)
                    THEN excluded.last_seen_at ELSE products.last_seen_at END,
                updated_at = excluded.updated_at
            """,
            (
                asin,
                title or None,
                brand or None,
                image_url or None,
                seen,
                first_seen_board_id,
                last_seen_at or seen,
                now,
                now,
            ),
        )

    def get_product(self, asin: str) -> dict[str, Any] | None:
        return _row_dict(self.conn.execute("SELECT * FROM products WHERE asin = ?", (asin,)).fetchone())

    def list_products(self) -> list[dict[str, Any]]:
        return _rows_dict(self.conn.execute("SELECT * FROM products ORDER BY asin"))

    def count_products(self) -> int:
        """products 表总行数（含从未抓到标题的商品）。"""
        row = self.conn.execute("SELECT COUNT(*) AS n FROM products").fetchone()
        return int(row["n"]) if row is not None else 0

    def list_titled_products(self) -> list[dict[str, Any]]:
        """所有有非空标题的商品（含候选/竞品；products 是全部已知 ASIN 的全集）。

        标题优先取 ``products.title``（榜单卡/商品页都会写入）；若为空则回退到
        ``product_profiles.title``。返回 ``[{"asin": ..., "title": ...}]``，按 asin 排序。
        供维护任务（如全量重分类）遍历，不修改任何数据。
        """
        rows = self.conn.execute(
            """
            SELECT p.asin AS asin,
                   COALESCE(NULLIF(TRIM(p.title), ''), NULLIF(TRIM(pf.title), '')) AS title
            FROM products p
            LEFT JOIN product_profiles pf ON pf.asin = p.asin
            WHERE COALESCE(NULLIF(TRIM(p.title), ''), NULLIF(TRIM(pf.title), '')) IS NOT NULL
            ORDER BY p.asin
            """
        ).fetchall()
        return [{"asin": str(row["asin"]), "title": str(row["title"])} for row in rows]

    # ------------------------------------------------------------------- pool
    def add_to_pool(
        self,
        asin: str,
        *,
        note: str | None = None,
        added_mode: str = "manual",
        added_at: str | None = None,
        title: str | None = None,
    ) -> bool:
        """加入候选池；已移除的重新加入时刷新 added_at。返回是否新加入（原本不在池中）。"""
        asin = asin.strip().upper()
        ts = added_at or utc_now_iso()
        with transaction(self.conn):
            self.ensure_product(asin, title=title)
            existing = self.conn.execute(
                "SELECT removed_at FROM competitor_pool WHERE asin = ?", (asin,)
            ).fetchone()
            was_active = existing is not None and existing["removed_at"] is None
            if existing is None:
                self.conn.execute(
                    "INSERT INTO competitor_pool(asin, added_at, removed_at, note, added_mode) "
                    "VALUES (?, ?, NULL, ?, ?)",
                    (asin, ts, note, added_mode),
                )
            elif not was_active:
                self.conn.execute(
                    "UPDATE competitor_pool SET added_at = ?, removed_at = NULL, note = ?, added_mode = ? "
                    "WHERE asin = ?",
                    (ts, note, added_mode, asin),
                )
            elif note is not None:
                self.conn.execute("UPDATE competitor_pool SET note = ? WHERE asin = ?", (note, asin))
        return not was_active

    def remove_from_pool(self, asin: str, *, removed_at: str | None = None) -> bool:
        ts = removed_at or utc_now_iso()
        cur = self.conn.execute(
            "UPDATE competitor_pool SET removed_at = ? WHERE asin = ? AND removed_at IS NULL",
            (ts, asin),
        )
        return cur.rowcount > 0

    def is_in_pool(self, asin: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM competitor_pool WHERE asin = ? AND removed_at IS NULL", (asin,)
        ).fetchone()
        return row is not None

    def list_pool_asins(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT asin FROM competitor_pool WHERE removed_at IS NULL ORDER BY added_at, asin"
        ).fetchall()
        return [row["asin"] for row in rows]

    def list_pool(self, *, include_removed: bool = False) -> list[dict[str, Any]]:
        where = "" if include_removed else "WHERE cp.removed_at IS NULL"
        rows = self.conn.execute(
            f"""
            SELECT cp.asin, cp.added_at, cp.removed_at, cp.note, cp.added_mode,
                   p.title, p.brand, p.image_url, p.first_seen_at, p.last_seen_at,
                   pf.status AS profile_status, pf.outcome AS profile_outcome,
                   pf.seller_store_id, pf.seller_store_name,
                   pf.brand_store_id, pf.brand_store_name,
                   pf.price_minor, pf.promo_text, pf.rating, pf.ratings_count,
                   pf.in_stock, pf.bsr_json, pf.last_ok_at, pf.last_attempt_at,
                   pf.last_error, pf.last_run_id
            FROM competitor_pool cp
            JOIN products p ON p.asin = cp.asin
            LEFT JOIN product_profiles pf ON pf.asin = cp.asin
            {where}
            ORDER BY cp.added_at DESC, cp.asin
            """
        ).fetchall()
        return _rows_dict(rows)

    def get_pool_item(self, asin: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM competitor_pool WHERE asin = ?", (asin,)
        ).fetchone()
        return _row_dict(row)

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        report_date: str,
        *,
        trigger_kind: str = "manual",
        started_at: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO refresh_runs(report_date, started_at, status, trigger_kind) VALUES (?, ?, 'running', ?)",
            (report_date, started_at or utc_now_iso(), trigger_kind),
        )
        return int(cur.lastrowid)

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        return _row_dict(self.conn.execute("SELECT * FROM refresh_runs WHERE id = ?", (run_id,)).fetchone())

    def get_latest_run(self) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute("SELECT * FROM refresh_runs ORDER BY id DESC LIMIT 1").fetchone()
        )

    def get_latest_running_run(self) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute(
                "SELECT * FROM refresh_runs WHERE status = 'running' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )

    def published_report_dates(self) -> list[str]:
        """已发布轮次的去重发布日（升序）；用于历史覆盖度判断。"""
        rows = self.conn.execute(
            "SELECT DISTINCT report_date FROM refresh_runs WHERE status = 'published' "
            "ORDER BY report_date"
        ).fetchall()
        return [row["report_date"] for row in rows]

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return _rows_dict(
            self.conn.execute("SELECT * FROM refresh_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        )

    def add_targets(self, run_id: int, targets: Iterable[dict[str, Any]]) -> int:
        """批量加入 refresh_targets；已存在的 target_key 保持不变（支持续跑）。"""
        now = utc_now_iso()
        count = 0
        for target in targets:
            kind = target["kind"]
            if kind not in KNOWN_TARGET_KINDS:
                raise ValueError(f"未知 target kind: {kind}")
            key = target.get("target_key") or self.make_target_key(
                kind, board_id=target.get("board_id"), asin=target.get("asin")
            )
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO refresh_targets(
                    run_id, target_key, kind, board_id, asin, required, status, attempts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?)
                """,
                (
                    run_id,
                    key,
                    kind,
                    target.get("board_id"),
                    target.get("asin"),
                    1 if target.get("required", True) else 0,
                    now,
                ),
            )
            count += cur.rowcount
        return count

    @staticmethod
    def make_target_key(kind: str, *, board_id: str | None = None, asin: str | None = None) -> str:
        if kind == "board":
            return f"board:{board_id}"
        if kind == "pool_asin":
            return f"pool:{asin}"
        if kind == "candidate_profile":
            return f"cand:{asin}"
        raise ValueError(kind)

    def get_targets(
        self,
        run_id: int,
        *,
        status: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        rows = self.conn.execute(
            f"SELECT * FROM refresh_targets WHERE {' AND '.join(clauses)} ORDER BY id", params
        ).fetchall()
        return _rows_dict(rows)

    def get_target(self, run_id: int, target_key: str) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute(
                "SELECT * FROM refresh_targets WHERE run_id = ? AND target_key = ?", (run_id, target_key)
            ).fetchone()
        )

    def mark_target(
        self,
        run_id: int,
        target_key: str,
        status: str,
        *,
        attempts: int | None = None,
        error: str | None = None,
    ) -> None:
        if status not in {"pending", "ok", "failed", "skipped"}:
            raise ValueError(f"非法目标状态: {status}")
        now = utc_now_iso()
        if attempts is not None:
            self.conn.execute(
                "UPDATE refresh_targets SET status = ?, attempts = ?, last_error = ?, updated_at = ? "
                "WHERE run_id = ? AND target_key = ?",
                (status, attempts, error, now, run_id, target_key),
            )
        else:
            self.conn.execute(
                "UPDATE refresh_targets SET status = ?, last_error = ?, updated_at = ? "
                "WHERE run_id = ? AND target_key = ?",
                (status, error, now, run_id, target_key),
            )

    def target_counts(self, run_id: int) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT kind, status, COUNT(*) AS n FROM refresh_targets WHERE run_id = ? GROUP BY kind, status",
            (run_id,),
        ).fetchall()
        result: dict[str, Any] = {
            "total": 0,
            "ok": 0,
            "failed": 0,
            "pending": 0,
            "skipped": 0,
            "by_kind": {},
        }
        for row in rows:
            key = f"{row['kind']}:{row['status']}"
            result["by_kind"][key] = row["n"]
            result["total"] += row["n"]
            result[row["status"]] = result.get(row["status"], 0) + row["n"]
        return result

    def set_run_status(
        self,
        run_id: int,
        status: str,
        *,
        error_summary: str | None = None,
        finished_at: str | None = None,
        coverage_status: str | None = None,
        coverage: dict[str, Any] | None = None,
    ) -> None:
        if status not in {"running", "failed", "published", "interrupted"}:
            raise ValueError(status)
        now = finished_at or utc_now_iso()
        self.conn.execute(
            "UPDATE refresh_runs SET status = ?, finished_at = ?, error_summary = COALESCE(?, error_summary), "
            "coverage_status = COALESCE(?, coverage_status), coverage_json = COALESCE(?, coverage_json) "
            "WHERE id = ?",
            (status, now, error_summary, coverage_status, _json(coverage), run_id),
        )

    def fail_run(self, run_id: int, error_summary: str) -> None:
        self.set_run_status(run_id, "failed", error_summary=error_summary)

    def resume_run(self, run_id: int) -> None:
        """续跑：恢复为 running 并清除上次失败摘要/完成时间；保留 coverage 字段。"""
        self.conn.execute(
            "UPDATE refresh_runs SET status = 'running', finished_at = NULL, error_summary = NULL "
            "WHERE id = ?",
            (run_id,),
        )

    def publish_run(
        self,
        run_id: int,
        *,
        coverage_status: str,
        coverage: dict[str, Any] | None = None,
        published_at: str | None = None,
    ) -> None:
        """发布：单事务把 run 标为 published 并更新 published_run_id。幂等。"""
        now = published_at or utc_now_iso()
        with transaction(self.conn):
            run = self.conn.execute(
                "SELECT status FROM refresh_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise KeyError(f"run 不存在: {run_id}")
            if run["status"] == "published":
                return
            self.conn.execute(
                "UPDATE refresh_runs SET status = 'published', finished_at = ?, published_at = ?, "
                "error_summary = NULL, coverage_status = ?, coverage_json = ? WHERE id = ?",
                (now, now, coverage_status, _json(coverage), run_id),
            )
            self.conn.execute(
                "INSERT INTO app_state(key, value) VALUES ('published_run_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(run_id),),
            )

    def interrupt_stale_runs(self) -> int:
        """应用/CLI 启动时调用：把上次进程留下的 running 改为 interrupted。"""
        now = utc_now_iso()
        cur = self.conn.execute(
            "UPDATE refresh_runs SET status = 'interrupted', finished_at = ?, "
            "error_summary = COALESCE(error_summary, '进程中断，本轮可继续') WHERE status = 'running'",
            (now,),
        )
        return cur.rowcount

    # ------------------------------------------------------------- raw pages
    def save_raw_page(
        self,
        run_id: int,
        *,
        source_url: str,
        page_type: str,
        body: bytes | str,
        fetched_at: str | None = None,
        board_id: str | None = None,
        asin: str | None = None,
        page_no: int | None = None,
        http_status: int | None = None,
        content_type: str | None = None,
        fetch_source: str = "http",
        notes: str | None = None,
    ) -> int:
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        digest = hashlib.sha256(raw).hexdigest()
        cur = self.conn.execute(
            """
            INSERT INTO raw_pages(
                run_id, fetched_at, source_url, page_type, board_id, asin, page_no,
                http_status, content_type, body, sha256, fetch_source, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                fetched_at or utc_now_iso(),
                source_url,
                page_type,
                board_id,
                asin,
                page_no,
                http_status,
                content_type,
                sqlite3.Binary(raw),
                digest,
                fetch_source,
                notes,
            ),
        )
        return int(cur.lastrowid)

    def get_raw_page(self, raw_page_id: int) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute("SELECT * FROM raw_pages WHERE id = ?", (raw_page_id,)).fetchone()
        )

    def list_raw_pages(
        self,
        run_id: int,
        *,
        board_id: str | None = None,
        asin: str | None = None,
        page_type: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if board_id is not None:
            clauses.append("board_id = ?")
            params.append(board_id)
        if asin is not None:
            clauses.append("asin = ?")
            params.append(asin)
        if page_type is not None:
            clauses.append("page_type = ?")
            params.append(page_type)
        rows = self.conn.execute(
            f"SELECT * FROM raw_pages WHERE {' AND '.join(clauses)} ORDER BY id", params
        ).fetchall()
        return _rows_dict(rows)

    def get_latest_raw_for_product(self, run_id: int, asin: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM raw_pages WHERE run_id = ? AND asin = ? AND page_type = 'product' "
            "ORDER BY id DESC LIMIT 1",
            (run_id, asin),
        ).fetchone()
        return _row_dict(row)

    # -------------------------------------------------------------- snapshots
    def save_snapshot(
        self,
        run_id: int,
        board_id: str,
        *,
        captured_at: str,
        report_date: str,
        pages_ok: int,
        items: list[dict[str, Any]],
        parser_version: str,
        field_coverage: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
    ) -> int:
        """写入一条榜单快照及 rank_observations。items 需按 rank_no 升序且 ASIN 唯一。"""
        with transaction(self.conn):
            cur = self.conn.execute(
                """
                INSERT INTO snapshots(
                    run_id, board_id, captured_at, report_date, pages_ok, items_valid,
                    parser_version, field_coverage_json, warnings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    board_id,
                    captured_at,
                    report_date,
                    pages_ok,
                    len(items),
                    parser_version,
                    _json(field_coverage),
                    _json(warnings),
                ),
            )
            snapshot_id = int(cur.lastrowid)
            for item in items:
                asin = str(item["asin"])
                title = item.get("title")
                image_url = item.get("image_url")
                self.ensure_product(
                    asin,
                    title=title,
                    image_url=image_url,
                    first_seen_board_id=board_id,
                    first_seen_at=captured_at,
                    last_seen_at=captured_at,
                )
                self.conn.execute(
                    """
                    INSERT INTO rank_observations(
                        snapshot_id, asin, rank_no, title, card_price_minor,
                        card_price_display, rating, ratings_count, is_sponsored,
                        badge, image_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot_id,
                        asin,
                        int(item["rank_no"]),
                        title,
                        item.get("card_price_minor"),
                        item.get("card_price_display"),
                        item.get("rating"),
                        item.get("ratings_count"),
                        1 if item.get("is_sponsored") else 0,
                        item.get("badge"),
                        image_url,
                    ),
                )
        return snapshot_id

    def get_snapshot(self, snapshot_id: int) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute("SELECT * FROM snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        )

    def get_snapshot_observations(self, snapshot_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rank_observations WHERE snapshot_id = ? ORDER BY rank_no", (snapshot_id,)
        ).fetchall()
        return _rows_dict(rows)

    def get_published_snapshot(self, run_id: int, board_id: str) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute(
                """
                SELECT s.* FROM snapshots s
                JOIN refresh_runs r ON r.id = s.run_id
                WHERE s.run_id = ? AND s.board_id = ? AND r.status = 'published'
                """,
                (run_id, board_id),
            ).fetchone()
        )

    def get_run_snapshot(self, run_id: int, board_id: str) -> dict[str, Any] | None:
        """本轮 staging 快照（不要求整轮已发布）；供候选画像规划使用。"""
        return _row_dict(
            self.conn.execute(
                "SELECT s.* FROM snapshots s WHERE s.run_id = ? AND s.board_id = ?",
                (run_id, board_id),
            ).fetchone()
        )

    def get_latest_published_snapshot(self, board_id: str) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute(
                """
                SELECT s.* FROM snapshots s
                JOIN refresh_runs r ON r.id = s.run_id
                WHERE s.board_id = ? AND r.status = 'published'
                ORDER BY s.report_date DESC, s.id DESC LIMIT 1
                """,
                (board_id,),
            ).fetchone()
        )

    def get_published_run_for_date(self, report_date: str) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute(
                "SELECT * FROM refresh_runs WHERE report_date = ? AND status = 'published' "
                "ORDER BY id DESC LIMIT 1",
                (report_date,),
            ).fetchone()
        )

    def get_snapshots_for_board(self, board_id: str, *, published_only: bool = True) -> list[dict[str, Any]]:
        join = "JOIN refresh_runs r ON r.id = s.run_id" if published_only else ""
        where = "AND r.status = 'published'" if published_only else ""
        rows = self.conn.execute(
            f"SELECT s.* FROM snapshots s {join} WHERE s.board_id = ? {where} "
            "ORDER BY s.report_date, s.id",
            (board_id,),
        ).fetchall()
        return _rows_dict(rows)

    # ------------------------------------------------------------- profiles
    def get_profile(self, asin: str) -> dict[str, Any] | None:
        return _row_dict(
            self.conn.execute("SELECT * FROM product_profiles WHERE asin = ?", (asin,)).fetchone()
        )

    def _upsert_profile_from_observation(
        self, asin: str, observation: dict[str, Any], *, status: str, now: str, run_id: int
    ) -> None:
        """内部使用：调用方负责事务。"""
        existing = self.conn.execute(
            "SELECT asin FROM product_profiles WHERE asin = ?", (asin,)
        ).fetchone()
        if existing is None:
            self.conn.execute(
                """
                INSERT INTO product_profiles(
                    asin, status, title, brand, outcome, seller_store_id, seller_store_name,
                    brand_store_id, brand_store_name, price_minor, promo_text, rating,
                    ratings_count, in_stock, bsr_json, last_error, last_attempt_at,
                    last_ok_at, last_run_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    asin,
                    status,
                    observation.get("title"),
                    observation.get("brand"),
                    observation.get("outcome"),
                    observation.get("seller_store_id"),
                    observation.get("seller_store_name"),
                    observation.get("brand_store_id"),
                    observation.get("brand_store_name"),
                    observation.get("price_minor"),
                    observation.get("promo_text"),
                    observation.get("rating"),
                    observation.get("ratings_count"),
                    observation.get("in_stock"),
                    _json(observation.get("bsr")),
                    now,
                    now,
                    run_id,
                    now,
                ),
            )
        else:
            self.conn.execute(
                """
                UPDATE product_profiles SET
                    status = ?, title = COALESCE(?, title), brand = COALESCE(?, brand),
                    outcome = ?, seller_store_id = ?, seller_store_name = ?,
                    brand_store_id = ?, brand_store_name = ?,
                    price_minor = ?, promo_text = ?, rating = ?, ratings_count = ?,
                    in_stock = ?, bsr_json = ?, last_error = NULL,
                    last_attempt_at = ?, last_ok_at = ?, last_run_id = ?, updated_at = ?
                WHERE asin = ?
                """,
                (
                    status,
                    observation.get("title"),
                    observation.get("brand"),
                    observation.get("outcome"),
                    observation.get("seller_store_id"),
                    observation.get("seller_store_name"),
                    observation.get("brand_store_id"),
                    observation.get("brand_store_name"),
                    observation.get("price_minor"),
                    observation.get("promo_text"),
                    observation.get("rating"),
                    observation.get("ratings_count"),
                    observation.get("in_stock"),
                    _json(observation.get("bsr")),
                    now,
                    now,
                    run_id,
                    now,
                    asin,
                ),
            )

    def record_profile_failure(self, asin: str, *, run_id: int, error: str, at: str | None = None) -> None:
        """可重试失败：保留上次成功画像字段，只把状态改为 failed。"""
        now = at or utc_now_iso()
        self.ensure_product(asin)
        row = self.conn.execute("SELECT asin FROM product_profiles WHERE asin = ?", (asin,)).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO product_profiles(asin, status, last_error, last_attempt_at, last_run_id, updated_at) "
                "VALUES (?, 'failed', ?, ?, ?, ?)",
                (asin, error[:1000], now, run_id, now),
            )
        else:
            self.conn.execute(
                "UPDATE product_profiles SET status = 'failed', last_error = ?, last_attempt_at = ?, "
                "last_run_id = ?, updated_at = ? WHERE asin = ?",
                (error[:1000], now, run_id, now, asin),
            )

    def save_product_observation(
        self,
        run_id: int,
        asin: str,
        *,
        observed_at: str,
        report_date: str,
        outcome: str,
        raw_page_id: int | None = None,
        title: str | None = None,
        brand: str | None = None,
        price_minor: int | None = None,
        currency: str | None = None,
        promo_text: str | None = None,
        rating: float | None = None,
        ratings_count: int | None = None,
        in_stock: bool | None = None,
        seller_store_id: str | None = None,
        seller_store_name: str | None = None,
        brand_store_id: str | None = None,
        brand_store_name: str | None = None,
        bsr: list[dict[str, Any]] | None = None,
        parser_version: str | None = None,
        warnings: list[str] | None = None,
    ) -> int:
        """记录一次产品页观察并更新画像。

        outcome 为 ok / unavailable / not_found；可重试的网络/解析失败不要调用本方法
        （由调用方 record_profile_failure），避免把失败写成“商品不存在/下架”。
        """
        if outcome not in {"ok", "unavailable", "not_found"}:
            raise ValueError(
                "outcome 必须是 ok/unavailable/not_found；可重试失败请调用 record_profile_failure"
            )
        actual_outcome = outcome
        observation = {
            "outcome": actual_outcome,
            "title": title,
            "brand": brand,
            "price_minor": price_minor,
            "currency": currency,
            "promo_text": promo_text,
            "rating": rating,
            "ratings_count": ratings_count,
            "in_stock": in_stock,
            "seller_store_id": seller_store_id,
            "seller_store_name": seller_store_name,
            "brand_store_id": brand_store_id,
            "brand_store_name": brand_store_name,
            "bsr": bsr,
        }
        now = observed_at or utc_now_iso()
        with transaction(self.conn):
            self.ensure_product(
                asin,
                title=title,
                brand=brand,
                first_seen_at=now,
                last_seen_at=now,
            )
            cur = self.conn.execute(
                """
                INSERT INTO product_observations(
                    run_id, asin, observed_at, report_date, outcome, title, brand,
                    price_minor, currency, promo_text, rating, ratings_count, in_stock,
                    seller_store_id, seller_store_name, brand_store_id, brand_store_name,
                    bsr_json, parser_version, raw_page_id, warnings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    asin,
                    now,
                    report_date,
                    actual_outcome,
                    title,
                    brand,
                    price_minor,
                    currency,
                    promo_text,
                    rating,
                    ratings_count,
                    None if in_stock is None else (1 if in_stock else 0),
                    seller_store_id,
                    seller_store_name,
                    brand_store_id,
                    brand_store_name,
                    _json(bsr),
                    parser_version,
                    raw_page_id,
                    _json(warnings),
                ),
            )
            obs_id = int(cur.lastrowid)
            profile_status = "ok" if actual_outcome == "ok" else "terminal"
            self._upsert_profile_from_observation(
                asin, observation, status=profile_status, now=now, run_id=run_id
            )
        return obs_id

    def get_product_observations(self, asin: str, *, limit: int = 90) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT po.* FROM product_observations po
            JOIN refresh_runs r ON r.id = po.run_id
            WHERE po.asin = ? AND r.status = 'published'
            ORDER BY po.observed_at DESC, po.id DESC LIMIT ?
            """,
            (asin, limit),
        ).fetchall()
        return _rows_dict(rows)

    # ---------------------------------------------------------------- labels
    def get_labels(self, asin: str, taxonomy_version: str | None = None) -> list[dict[str, Any]]:
        if taxonomy_version is None:
            row = self.conn.execute(
                "SELECT taxonomy_version FROM product_labels WHERE asin = ? ORDER BY updated_at DESC LIMIT 1",
                (asin,),
            ).fetchone()
            if row is None:
                return []
            taxonomy_version = row["taxonomy_version"]
        rows = self.conn.execute(
            "SELECT * FROM product_labels WHERE asin = ? AND taxonomy_version = ? "
            "ORDER BY dimension, is_primary DESC, confidence DESC, label",
            (asin, taxonomy_version),
        ).fetchall()
        return _rows_dict(rows)

    def label_map(self, asin: str, taxonomy_version: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {dim: [] for dim in LABEL_DIMENSIONS}
        for row in self.get_labels(asin, taxonomy_version):
            out.setdefault(row["dimension"], []).append(row["label"])
        return out

    def save_auto_labels(
        self,
        asin: str,
        taxonomy_version: str,
        hits: Iterable[dict[str, Any]],
        *,
        updated_at: str | None = None,
    ) -> int:
        """替换自动标签；已有手动锁定的维度完全跳过。hits 需含 dimension/label/is_primary/confidence/method/evidence。"""
        now = updated_at or utc_now_iso()
        hits_list = list(hits)
        with transaction(self.conn):
            self.ensure_product(asin)
            locked_dims = {
                row["dimension"]
                for row in self.conn.execute(
                    "SELECT DISTINCT dimension FROM product_labels "
                    "WHERE asin = ? AND taxonomy_version = ? AND locked = 1",
                    (asin, taxonomy_version),
                ).fetchall()
            }
            self.conn.execute(
                "DELETE FROM product_labels WHERE asin = ? AND taxonomy_version = ? AND locked = 0",
                (asin, taxonomy_version),
            )
            inserted = 0
            seen: set[tuple[str, str]] = set()
            for hit in hits_list:
                dim = str(hit["dimension"])
                if dim not in LABEL_DIMENSIONS or dim in locked_dims:
                    continue
                label = str(hit["label"])
                if (dim, label) in seen:
                    continue
                seen.add((dim, label))
                evidence = hit.get("evidence")
                self.conn.execute(
                    """
                    INSERT INTO product_labels(
                        asin, taxonomy_version, dimension, label, is_primary, confidence,
                        method, evidence_json, locked, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        asin,
                        taxonomy_version,
                        dim,
                        label,
                        1 if hit.get("is_primary") else 0,
                        float(hit.get("confidence", 0.0)),
                        str(hit.get("method", "rule")),
                        _json(evidence if evidence is not None else []),
                        now,
                    ),
                )
                inserted += 1
        return inserted

    def set_manual_labels(
        self,
        asin: str,
        taxonomy_version: str,
        dimension: str,
        labels: Iterable[str],
        *,
        updated_at: str | None = None,
    ) -> None:
        """手动校正并锁定一个维度。labels 为空表示清除该维度（解锁）。"""
        if dimension not in LABEL_DIMENSIONS:
            raise ValueError(f"未知维度: {dimension}")
        labels_clean = [str(label).strip() for label in labels if str(label).strip()]
        if dimension in SINGLE_CHOICE_DIMENSIONS and len(labels_clean) > 1:
            raise ValueError(f"{dimension} 是单选项，只能选一个标签")
        now = updated_at or utc_now_iso()
        with transaction(self.conn):
            self.ensure_product(asin)
            self.conn.execute(
                "DELETE FROM product_labels WHERE asin = ? AND taxonomy_version = ? AND dimension = ?",
                (asin, taxonomy_version, dimension),
            )
            for i, label in enumerate(dict.fromkeys(labels_clean)):
                self.conn.execute(
                    """
                    INSERT INTO product_labels(
                        asin, taxonomy_version, dimension, label, is_primary, confidence,
                        method, evidence_json, locked, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1.0, 'manual', ?, 1, ?)
                    """,
                    (
                        asin,
                        taxonomy_version,
                        dimension,
                        label,
                        1 if (dimension in SINGLE_CHOICE_DIMENSIONS) else 0,
                        _json(["manual"]),
                        now,
                    ),
                )

    def clear_manual_labels(self, asin: str, taxonomy_version: str, dimension: str) -> None:
        """解除某维度手动锁定并清空该维度标签；下次自动分类会重新填。"""
        self.conn.execute(
            "DELETE FROM product_labels WHERE asin = ? AND taxonomy_version = ? AND dimension = ?",
            (asin, taxonomy_version, dimension),
        )

    def list_locked_dimensions(self, asin: str, taxonomy_version: str) -> set[str]:
        return {
            row["dimension"]
            for row in self.conn.execute(
                "SELECT DISTINCT dimension FROM product_labels WHERE asin = ? AND taxonomy_version = ? AND locked = 1",
                (asin, taxonomy_version),
            ).fetchall()
        }

    # -------------------------------------------------------- maintenance helpers
    def list_labeled_asins(self, taxonomy_version: str, *, auto_only: bool = False) -> set[str]:
        """拥有指定分类版本标签的 ASIN 集合；``auto_only=True`` 时只算自动标签（locked=0）。

        只读批量 helper：``reclassify --if-version-changed`` 判断“缺失自动标签”时避免逐商品查询。
        """
        sql = "SELECT DISTINCT asin FROM product_labels WHERE taxonomy_version = ?"
        if auto_only:
            sql += " AND locked = 0"
        rows = self.conn.execute(sql, (taxonomy_version,)).fetchall()
        return {str(row["asin"]) for row in rows}
