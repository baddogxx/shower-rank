"""数据维护测试：按 taxonomy 全量重分类 / 版本化幂等应用（v0.3.0 数据兼容）。

覆盖：
* ``reclassify_all``：全量重写自动标签、标题回退（products.title → product_profiles.title）、
  无标题跳过、旧版本标签保留、locked 维度保留且重新计算其余维度；
* ``only_missing``：只补当前版本没有自动标签的商品，已有自动标签不重写；只有手动锁定
  维度的商品仍会被补齐；重复运行幂等；
* 失败隔离：单个商品失败不阻断整批、错误明细上限 ``MAX_ERRORS``、``ensure_taxonomy_applied``
  仅在全部成功时记录版本（部分失败后重跑可自愈）；
* ``ensure_taxonomy_applied``：首次运行、版本变化、版本未变（noop 不改写标签/时间戳）、
  空库、版本记录读写，以及 app_state 键名 ``taxonomy_applied_version``；
* 统计 dict 可 JSON 序列化（CLI ``--json`` 依赖）。

测试使用内嵌的迷你 taxonomy（与真实配置同 schema），只依赖仓库公开的 Repository 接口。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from rankwatch import maintenance  # noqa: E402
from rankwatch.db import connect, init_db  # noqa: E402
from rankwatch.maintenance import (  # noqa: E402
    MAX_ERRORS,
    TAXONOMY_APPLIED_KEY,
    ensure_taxonomy_applied,
    reclassify_all,
    taxonomy_applied_version,
)
from rankwatch.repository import Repository  # noqa: E402
from rankwatch.taxonomy import Taxonomy  # noqa: E402

# --------------------------------------------------------------------------- 迷你 taxonomy
TAX_V1 = """\
version: "1.0.0"
dimensions:
  - key: form
    name: 形态
    multi: false
    labels:
      - key: single_curtain
        name: 单幅浴帘
        patterns:
          - \\bshower\\s+curtain\\b
      - key: unknown
        name: 未知
        patterns: []
  - key: material
    name: 材质
    multi: false
    labels:
      - key: waffle
        name: 华夫格
        patterns:
          - \\bwaffle\\b
      - key: unknown
        name: 未知
        patterns: []
  - key: style
    name: 风格
    multi: true
    labels:
      - key: solid_neutral
        name: 纯色中性
        patterns:
          - \\bwhite\\b
  - key: features
    name: 功能
    multi: true
    labels:
      - key: quick_dry
        name: 快干
        patterns:
          - \\bquick\\s+dry\\b
  - key: size
    name: 尺寸
    multi: false
    labels:
      - key: standard_72x72
        name: 标准 72x72
        patterns:
          - \\b72\\s*x\\s*72\\b
      - key: unknown
        name: 未知
        patterns: []
"""

# v2：版本号升高；material 增加 linen，features 增加 water_repellent，style 增加 boho。
TAX_V2 = """\
version: "2.0.0"
dimensions:
  - key: form
    name: 形态
    multi: false
    labels:
      - key: single_curtain
        name: 单幅浴帘
        patterns:
          - \\bshower\\s+curtain\\b
      - key: unknown
        name: 未知
        patterns: []
  - key: material
    name: 材质
    multi: false
    labels:
      - key: waffle
        name: 华夫格
        patterns:
          - \\bwaffle\\b
      - key: linen
        name: 亚麻
        patterns:
          - \\blinen\\b
      - key: unknown
        name: 未知
        patterns: []
  - key: style
    name: 风格
    multi: true
    labels:
      - key: solid_neutral
        name: 纯色中性
        patterns:
          - \\bwhite\\b
      - key: boho
        name: 波西米亚
        patterns:
          - \\bboho\\b
  - key: features
    name: 功能
    multi: true
    labels:
      - key: quick_dry
        name: 快干
        patterns:
          - \\bquick\\s+dry\\b
      - key: water_repellent
        name: 防泼水
        patterns:
          - \\bwater\\s+repell?ent\\b
  - key: size
    name: 尺寸
    multi: false
    labels:
      - key: standard_72x72
        name: 标准 72x72
        patterns:
          - \\b72\\s*x\\s*72\\b
      - key: unknown
        name: 未知
        patterns: []
"""

TITLE_FULL = "Waffle Shower Curtain White Quick Dry 72x72"
TITLE_PLAIN = "Plain Shower Curtain"
TITLE_LINEN = "Linen Shower Curtain"

TS1 = "2026-02-01T00:00:00Z"
TS2 = "2026-03-01T00:00:00Z"


# --------------------------------------------------------------------------- fixtures / helpers
@pytest.fixture()
def tax_v1() -> Taxonomy:
    return Taxonomy.from_text(TAX_V1)


@pytest.fixture()
def tax_v2() -> Taxonomy:
    return Taxonomy.from_text(TAX_V2)


@pytest.fixture()
def repo(tmp_path: Path):
    path = tmp_path / "maintenance.db"
    init_db(path)
    conn = connect(path)
    try:
        yield Repository(conn)
    finally:
        conn.close()


def _add_product(
    repo: Repository,
    asin: str,
    *,
    title: str | None = None,
    profile_title: str | None = None,
) -> None:
    """建商品；title 写入 products.title，profile_title 写入 product_profiles.title。"""
    repo.ensure_product(asin)
    if title is not None:
        repo.conn.execute("UPDATE products SET title = ? WHERE asin = ?", (title, asin))
    if profile_title is not None:
        repo.conn.execute(
            "INSERT INTO product_profiles(asin, title, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(asin) DO UPDATE SET title = excluded.title",
            (asin, profile_title, TS1),
        )
    repo.conn.commit()


def _label_map(repo: Repository, asin: str, version: str) -> dict[str, list[str]]:
    return repo.label_map(asin, version)


def _label_rows(repo: Repository, asin: str, version: str) -> list[dict]:
    return [dict(row) for row in repo.get_labels(asin, version)]


def _update_times(repo: Repository, asin: str, version: str) -> set[str]:
    return {row["updated_at"] for row in repo.get_labels(asin, version)}


# =========================================================================== reclassify_all
class TestReclassifyAll:
    def test_writes_labels_for_all_titled_products(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["taxonomy_version"] == "1.0.0"
        assert stats["total"] == 2
        assert stats["processed"] == 2
        assert stats["skipped"] == 0
        assert stats["skipped_no_title"] == 0
        assert stats["labels_written"] == 5 + 3
        assert stats["locked_dimensions"] == 0
        assert stats["failed"] == 0
        assert stats["errors"] == []
        assert stats["errors_truncated"] is False
        assert stats["only_missing"] is False
        assert stats["updated_at"] == TS1

        # 五个维度都写入当前版本的行；单选未知兜底、多选无命中不写行。
        assert _label_map(repo, "B000000001", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral"],
            "features": ["quick_dry"],
            "size": ["standard_72x72"],
        }
        assert _label_map(repo, "B000000002", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["unknown"],
            "style": [],
            "features": [],
            "size": ["unknown"],
        }
        # 没有旧版本标签行；时间戳为注入值。
        assert _label_map(repo, "B000000001", "0.9.0") == {d: [] for d in ("form", "material", "style", "features", "size")}
        assert _update_times(repo, "B000000001", "1.0.0") == {TS1}

    def test_label_rows_carry_rule_metadata_and_evidence(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)

        reclassify_all(repo, tax_v1, now=TS1)

        rows = _label_rows(repo, "B000000001", "1.0.0")
        assert len(rows) == 5
        assert all(row["method"] == "rule" for row in rows)
        assert all(row["locked"] == 0 for row in rows)
        assert all(row["confidence"] == pytest.approx(0.9) for row in rows)
        by_dim = {row["dimension"]: row for row in rows}
        assert by_dim["form"]["label"] == "single_curtain"
        assert by_dim["form"]["is_primary"] == 1
        # Repository 读出时已把 evidence_json 解码：命中为原始匹配文本。
        assert by_dim["form"]["evidence_json"] == "Shower Curtain"
        assert by_dim["material"]["label"] == "waffle"
        assert by_dim["material"]["evidence_json"] == "Waffle"
        assert by_dim["size"]["is_primary"] == 1
        assert by_dim["size"]["evidence_json"] == "72x72"
        # 多选只写命中的标签：features 仅 quick_dry。
        assert [row["label"] for row in rows if row["dimension"] == "features"] == ["quick_dry"]
        # unknown 兜底：evidence 落库为 []，仍是主标签（TITLE_PLAIN 无材质/尺寸信息）。
        plain_rows = {row["dimension"]: row for row in _label_rows(repo, "B000000002", "1.0.0")}
        assert plain_rows["material"]["label"] == "unknown"
        assert plain_rows["material"]["evidence_json"] == []
        assert plain_rows["material"]["is_primary"] == 1
        assert plain_rows["size"]["label"] == "unknown"
        assert plain_rows["size"]["evidence_json"] == []
        assert plain_rows["size"]["is_primary"] == 1

    def test_profile_title_used_when_products_title_missing(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_PLAIN)
        _add_product(repo, "B000000002")  # products.title 为 NULL
        _add_product(repo, "B000000003", title="   ", profile_title=TITLE_FULL)  # 空白标题回退
        _add_product(repo, "B000000004", title=TITLE_FULL, profile_title="   ")  # 空 profile 标题忽略
        _add_product(repo, "B000000005")  # 完全无标题 → skipped_no_title

        stats = reclassify_all(repo, tax_v1, now=TS1)

        # 有标题：B1（products.title）、B3（空白 title 回退 profile.title）、B4（products.title）；
        # 无标题：B2（NULL）、B5（完全无标题）。
        assert stats["total"] == 3
        assert stats["processed"] == 3
        assert stats["skipped_no_title"] == 2
        assert stats["labels_written"] == 3 + 5 + 5
        # 仅 profile 有标题的商品被分类（3 个标签：form/material unknown/size unknown）
        assert _label_map(repo, "B000000003", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral"],
            "features": ["quick_dry"],
            "size": ["standard_72x72"],
        }
        assert repo.get_labels("B000000002", "1.0.0") == []
        assert repo.get_labels("B000000005", "1.0.0") == []

    def test_empty_database_is_a_noop(self, repo: Repository, tax_v1: Taxonomy) -> None:
        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["total"] == 0
        assert stats["processed"] == 0
        assert stats["skipped_no_title"] == 0
        assert stats["labels_written"] == 0
        assert stats["failed"] == 0
        assert stats["errors"] == []
        assert stats["errors_truncated"] is False

    def test_only_products_without_any_title_count_as_skipped(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001")
        repo.conn.execute("UPDATE products SET title = '  ' WHERE asin = 'B000000001'")
        repo.conn.commit()

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["total"] == 0
        assert stats["processed"] == 0
        assert stats["skipped_no_title"] == 1
        assert stats["labels_written"] == 0

    def test_manual_locks_are_preserved_and_counted(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        repo.set_manual_labels("B000000001", "1.0.0", "material", ["cotton"], updated_at=TS1)
        repo.set_manual_labels("B000000001", "1.0.0", "features", ["water_repellent"], updated_at=TS1)

        stats = reclassify_all(repo, tax_v1, now=TS2)

        assert stats["processed"] == 1
        assert stats["failed"] == 0
        assert stats["locked_dimensions"] == 2
        # 锁定的两个维度原样保留（手动值、locked=1、时间戳不变）
        assert _label_map(repo, "B000000001", "1.0.0")["material"] == ["cotton"]
        assert _label_map(repo, "B000000001", "1.0.0")["features"] == ["water_repellent"]
        locked_rows = [row for row in _label_rows(repo, "B000000001", "1.0.0") if row["locked"] == 1]
        assert {row["dimension"] for row in locked_rows} == {"material", "features"}
        assert all(row["method"] == "manual" for row in locked_rows)
        assert all(row["updated_at"] == TS1 for row in locked_rows)
        # 其余三个维度用当前 taxonomy 重写（5 个命中 - 2 个锁定维度 = 3 行）
        assert stats["labels_written"] == 3
        assert _label_map(repo, "B000000001", "1.0.0")["form"] == ["single_curtain"]
        assert _label_map(repo, "B000000001", "1.0.0")["style"] == ["solid_neutral"]
        assert _label_map(repo, "B000000001", "1.0.0")["size"] == ["standard_72x72"]
        auto_rows = [row for row in _label_rows(repo, "B000000001", "1.0.0") if row["locked"] == 0]
        assert {row["dimension"] for row in auto_rows} == {"form", "style", "size"}
        assert all(row["updated_at"] == TS2 for row in auto_rows)

    def test_full_reclassify_replaces_stale_auto_labels_from_old_taxonomy(self, repo: Repository) -> None:
        """v2 规则变化：v1 写下的 linen=unknown 被 v2 的 linen 覆盖；v1 标签行保留作历史。"""
        _add_product(repo, "B000000001", title=TITLE_LINEN)
        reclassify_all(repo, Taxonomy.from_text(TAX_V1), now=TS1)
        assert _label_map(repo, "B000000001", "1.0.0")["material"] == ["unknown"]

        stats = reclassify_all(repo, Taxonomy.from_text(TAX_V2), now=TS2)

        assert stats["processed"] == 1
        assert stats["labels_written"] == 3
        rows = _label_rows(repo, "B000000001", "2.0.0")
        assert {row["dimension"]: row["label"] for row in rows} == {
            "form": "single_curtain",
            "material": "linen",
            "size": "unknown",
        }
        assert _label_map(repo, "B000000001", "2.0.0")["material"] == ["linen"]
        assert all(row["updated_at"] == TS2 for row in rows)
        # 旧版本行不被删除/改写
        old_rows = _label_rows(repo, "B000000001", "1.0.0")
        assert len(old_rows) == 3
        assert all(row["updated_at"] == TS1 for row in old_rows)

    def test_full_reclassify_overwrites_same_version_auto_labels(self, repo: Repository, tax_v1: Taxonomy) -> None:
        header = "B000000001"
        _add_product(repo, header, title=TITLE_FULL)
        reclassify_all(repo, tax_v1, now=TS1)
        # 模拟旧口径/脏数据：同版本下多写了一行自动标签
        repo.conn.execute(
            "INSERT INTO product_labels(asin, taxonomy_version, dimension, label, is_primary, confidence, "
            "method, evidence_json, locked, updated_at) VALUES (?, '1.0.0', 'features', 'stale_feature', 0, 0.9, "
            "'rule', '[]', 0, ?)",
            (header, TS1),
        )
        repo.conn.commit()
        assert _label_map(repo, header, "1.0.0")["features"] == ["quick_dry", "stale_feature"]

        stats = reclassify_all(repo, tax_v1, now=TS2)

        assert stats["labels_written"] == 5
        assert _label_map(repo, header, "1.0.0")["features"] == ["quick_dry"]
        assert _update_times(repo, header, "1.0.0") == {TS2}

    def test_returns_json_serialisable_stats(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        encoded = json.dumps(stats, ensure_ascii=False)
        assert json.loads(encoded) == stats
        # now 接受 datetime，统一落 UTC 秒精度 ISO
        dt_stats = reclassify_all(repo, tax_v1, now=datetime(2026, 2, 1, 8, 0, tzinfo=timezone.utc))
        assert dt_stats["updated_at"] == "2026-02-01T08:00:00Z"
        assert _update_times(repo, "B000000001", "1.0.0") == {"2026-02-01T08:00:00Z"}

    def test_default_now_is_utc_iso(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)

        stats = reclassify_all(repo, tax_v1)

        assert stats["updated_at"].endswith("Z")
        assert _update_times(repo, "B000000001", "1.0.0") == {stats["updated_at"]}


# =========================================================================== only_missing
class TestOnlyMissing:
    def test_only_missing_skips_products_with_auto_labels(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)
        first = reclassify_all(repo, tax_v1, now=TS1)
        assert first["processed"] == 2 and first["labels_written"] == 8

        # 新增一个有标题但没有标签的商品
        _add_product(repo, "B000000003", title=TITLE_LINEN)
        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)

        assert stats["only_missing"] is True
        assert stats["total"] == 3
        assert stats["processed"] == 1
        assert stats["skipped"] == 2
        assert stats["labels_written"] == 3
        assert stats["failed"] == 0
        assert stats["errors"] == []
        # 被跳过的商品：标签与 updated_at 保持第一次运行的结果
        assert _update_times(repo, "B000000001", "1.0.0") == {TS1}
        assert _update_times(repo, "B000000002", "1.0.0") == {TS1}
        # 新商品：用本次时间戳补齐
        assert _update_times(repo, "B000000003", "1.0.0") == {TS2}
        assert _label_map(repo, "B000000003", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["unknown"],
            "style": [],
            "features": [],
            "size": ["unknown"],
        }

    def test_only_missing_is_idempotent(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)
        reclassify_all(repo, tax_v1, now=TS1)

        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)

        assert stats["processed"] == 0
        assert stats["skipped"] == 2
        assert stats["labels_written"] == 0
        assert stats["failed"] == 0
        assert _update_times(repo, "B000000001", "1.0.0") == {TS1}

    def test_only_missing_does_not_rewrite_dirty_same_version_labels(self, repo: Repository, tax_v1: Taxonomy) -> None:
        """已有自动标签（即使内容是旧口径）视为“已补齐”，只有完全无自动标签的才处理。"""
        _add_product(repo, "B000000001", title=TITLE_FULL)
        # 手工造一条同版本、同维度但 label 过时的自动标签（不是当前规则能产出的值）
        repo.ensure_product("B000000001")
        repo.conn.execute(
            "INSERT INTO product_labels(asin, taxonomy_version, dimension, label, is_primary, confidence, "
            "method, evidence_json, locked, updated_at) VALUES ('B000000001', '1.0.0', 'material', 'stale', 1, 0.9, "
            "'rule', '[]', 0, ?)",
            (TS1,),
        )
        repo.conn.commit()

        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)

        assert stats["processed"] == 0
        assert stats["skipped"] == 1
        assert stats["labels_written"] == 0
        assert _label_map(repo, "B000000001", "1.0.0")["material"] == ["stale"]
        assert _update_times(repo, "B000000001", "1.0.0") == {TS1}

    def test_only_missing_treats_manual_lock_only_product_as_missing(
        self, repo: Repository, tax_v1: Taxonomy
    ) -> None:
        """只有手动锁定行（locked=1）的商品没有自动标签：应补齐其余维度，锁定维度保留。"""
        _add_product(repo, "B000000001", title=TITLE_FULL)
        repo.set_manual_labels("B000000001", "1.0.0", "material", ["cotton"], updated_at=TS1)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)
        reclassify_all(repo, tax_v1, now=TS1)  # 两个商品都获得完整标签
        repo.ensure_product("B000000003")
        repo.conn.execute("UPDATE products SET title = ? WHERE asin = 'B000000003'", (TITLE_FULL,))
        # B000000003 只有手动锁定行，没有自动标签
        repo.set_manual_labels("B000000003", "1.0.0", "size", ["standard_72x72"], updated_at=TS1)
        repo.conn.commit()

        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)

        assert stats["total"] == 3
        assert stats["skipped"] == 2  # B1/B2 已有自动标签
        assert stats["processed"] == 1  # B3 只有锁定行 → 需要补
        assert stats["locked_dimensions"] == 1
        # 5 个命中 - 1 个锁定维度（size）= 4 行自动标签；size 保留手动值
        assert stats["labels_written"] == 4
        assert _label_map(repo, "B000000003", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral"],
            "features": ["quick_dry"],
            "size": ["standard_72x72"],
        }
        size_rows = [row for row in _label_rows(repo, "B000000003", "1.0.0") if row["dimension"] == "size"]
        assert len(size_rows) == 1
        assert size_rows[0]["locked"] == 1
        assert size_rows[0]["method"] == "manual"
        assert size_rows[0]["updated_at"] == TS1

    def test_only_missing_does_not_count_other_version_labels(self, repo: Repository, tax_v1: Taxonomy) -> None:
        """只有旧版本标签行的商品，在当前版本下仍然“缺失”，应被补齐。"""
        _add_product(repo, "B000000001", title=TITLE_PLAIN)
        reclassify_all(repo, tax_v1, now=TS1)  # 只写 1.0.0 行

        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)
        assert stats["processed"] == 0 and stats["skipped"] == 1  # 当前版本已有自动标签

        # 把当前版本行改名成旧版本 → 当前版本视为缺失
        repo.conn.execute("UPDATE product_labels SET taxonomy_version = '0.9.0' WHERE taxonomy_version = '1.0.0'")
        repo.conn.commit()
        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS2)

        assert stats["processed"] == 1
        assert stats["skipped"] == 0
        assert stats["labels_written"] == 3
        assert _label_map(repo, "B000000001", "1.0.0")["form"] == ["single_curtain"]
        # 旧版本标签仍保留
        assert _label_map(repo, "B000000001", "0.9.0")["form"] == ["single_curtain"]

    def test_only_missing_reports_no_title_products(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002")  # 无标题

        stats = reclassify_all(repo, tax_v1, only_missing=True, now=TS1)

        assert stats["total"] == 1
        assert stats["processed"] == 1
        assert stats["skipped"] == 0
        assert stats["skipped_no_title"] == 1


# =========================================================================== 失败隔离与截断
class TestFailureIsolation:
    def test_single_product_failure_does_not_abort_batch(self, repo: Repository, tax_v1: Taxonomy, monkeypatch) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_FULL)
        _add_product(repo, "B000000003", title=TITLE_PLAIN)
        original = repo.save_auto_labels

        def flaky(asin, taxonomy_version, hits, *, updated_at=None):
            if asin == "B000000002":
                raise RuntimeError("boom on save")
            return original(asin, taxonomy_version, hits, updated_at=updated_at)

        monkeypatch.setattr(repo, "save_auto_labels", flaky)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["total"] == 3
        assert stats["processed"] == 2
        assert stats["failed"] == 1
        assert stats["labels_written"] == 5 + 3
        assert stats["errors"] == [{"asin": "B000000002", "error": "RuntimeError: boom on save"}]
        assert stats["errors_truncated"] is False
        # 失败商品没有任何行；其他商品正常写入
        assert repo.get_labels("B000000002", "1.0.0") == []
        assert _label_map(repo, "B000000001", "1.0.0")["form"] == ["single_curtain"]
        assert _label_map(repo, "B000000003", "1.0.0")["form"] == ["single_curtain"]
        # 无 locked 计数（失败商品的锁定维度不计入）
        assert stats["locked_dimensions"] == 0

    def test_error_details_are_capped_but_failed_count_is_complete(self, repo: Repository, tax_v1: Taxonomy, monkeypatch) -> None:
        total = MAX_ERRORS + 3
        for i in range(total):
            _add_product(repo, f"B{i:09d}", title=TITLE_PLAIN)

        def always_fail(asin, taxonomy_version, hits, *, updated_at=None):
            raise ValueError(f"bad {asin}")

        monkeypatch.setattr(repo, "save_auto_labels", always_fail)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert MAX_ERRORS == 20
        assert stats["total"] == total
        assert stats["failed"] == total
        assert stats["processed"] == 0
        assert stats["labels_written"] == 0
        assert len(stats["errors"]) == MAX_ERRORS
        assert stats["errors_truncated"] is True
        assert all(set(err) == {"asin", "error"} for err in stats["errors"])
        assert all(err["error"].startswith("ValueError: bad ") for err in stats["errors"])
        # 明细保留前 MAX_ERRORS 个（按遍历顺序）
        assert [err["asin"] for err in stats["errors"]] == [f"B{i:09d}" for i in range(MAX_ERRORS)]

    def test_failure_with_exactly_max_errors_is_not_truncated(self, repo: Repository, tax_v1: Taxonomy, monkeypatch) -> None:
        for i in range(MAX_ERRORS):
            _add_product(repo, f"B{i:09d}", title=TITLE_PLAIN)

        def always_fail(asin, taxonomy_version, hits, *, updated_at=None):
            raise RuntimeError("x")

        monkeypatch.setattr(repo, "save_auto_labels", always_fail)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["failed"] == MAX_ERRORS
        assert len(stats["errors"]) == MAX_ERRORS
        assert stats["errors_truncated"] is False

    def test_classification_failure_does_not_abort_batch(self, repo: Repository, tax_v1: Taxonomy, monkeypatch) -> None:
        """分类阶段抛异常同样只影响该商品：其余商品照常落库，失败计入 errors。"""
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_FULL)
        original_hits = maintenance._taxonomy_hits
        calls = {"n": 0}

        def flaky_hits(taxonomy, title):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("classifier down")
            return original_hits(taxonomy, title)

        monkeypatch.setattr(maintenance, "_taxonomy_hits", flaky_hits)

        stats = reclassify_all(repo, tax_v1, now=TS1)

        assert stats["total"] == 2
        assert stats["failed"] == 1
        assert stats["processed"] == 1
        assert stats["labels_written"] == 5
        assert stats["errors"] == [{"asin": "B000000002", "error": "RuntimeError: classifier down"}]
        assert stats["errors_truncated"] is False
        assert _label_map(repo, "B000000001", "1.0.0")["form"] == ["single_curtain"]
        assert repo.get_labels("B000000002", "1.0.0") == []


# =========================================================================== app_state 版本记录
class TestTaxonomyAppliedVersion:
    def test_key_name_is_stable_contract(self) -> None:
        assert TAXONOMY_APPLIED_KEY == "taxonomy_applied_version"

    def test_unset_returns_none(self, repo: Repository) -> None:
        assert taxonomy_applied_version(repo) is None
        assert repo.get_state(TAXONOMY_APPLIED_KEY) is None

    def test_returns_trimmed_value_and_blank_as_none(self, repo: Repository) -> None:
        repo.set_state(TAXONOMY_APPLIED_KEY, " 2.0.0 ")
        assert taxonomy_applied_version(repo) == "2.0.0"

        repo.set_state(TAXONOMY_APPLIED_KEY, "   ")
        assert taxonomy_applied_version(repo) is None

        repo.set_state(TAXONOMY_APPLIED_KEY, "")
        assert taxonomy_applied_version(repo) is None


# =========================================================================== ensure_taxonomy_applied
class TestEnsureTaxonomyApplied:
    def test_first_run_applies_and_records_version(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)

        stats = ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        assert stats["applied"] is True
        assert stats["noop"] is False
        assert stats["reason"] == "first_run"
        assert stats["previous_version"] is None
        assert stats["recorded"] is True
        assert stats["taxonomy_version"] == "1.0.0"
        # 同时带 reclassify 的全部统计键
        assert stats["total"] == 2
        assert stats["processed"] == 2
        assert stats["skipped"] == 0
        assert stats["labels_written"] == 8
        assert stats["locked_dimensions"] == 0
        assert stats["failed"] == 0
        assert stats["errors"] == []
        assert stats["errors_truncated"] is False
        assert stats["only_missing"] is False
        assert stats["updated_at"] == TS1
        # 版本已记录，标签已写入
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"
        assert taxonomy_applied_version(repo) == "1.0.0"
        assert _label_map(repo, "B000000001", "1.0.0")["form"] == ["single_curtain"]

    def test_second_run_with_same_version_is_noop(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002")
        first = ensure_taxonomy_applied(repo, tax_v1, now=TS1)
        assert first["applied"] is True

        second = ensure_taxonomy_applied(repo, tax_v1, now=TS2)

        assert second["applied"] is False
        assert second["noop"] is True
        assert second["reason"] == "up_to_date"
        assert second["recorded"] is False
        assert second["previous_version"] == "1.0.0"
        assert second["taxonomy_version"] == "1.0.0"
        assert second["total"] == 1
        assert second["processed"] == 0
        assert second["skipped"] == 0
        assert second["skipped_no_title"] == 1
        assert second["labels_written"] == 0
        assert second["locked_dimensions"] == 0
        assert second["failed"] == 0
        assert second["errors"] == []
        assert second["errors_truncated"] is False
        assert second["only_missing"] is False
        assert second["updated_at"] == TS2
        # 标签与时间戳完全没被改写
        assert _update_times(repo, "B000000001", "1.0.0") == {TS1}
        assert _label_map(repo, "B000000001", "1.0.0") == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral"],
            "features": ["quick_dry"],
            "size": ["standard_72x72"],
        }
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"

    def test_noop_does_not_backfill_when_version_matches(self, repo: Repository, tax_v1: Taxonomy) -> None:
        """版本记录存在即视为已应用：即便有商品缺标签，也不会在 noop 路径偷偷重写。"""
        _add_product(repo, "B000000001", title=TITLE_FULL)
        repo.set_state(TAXONOMY_APPLIED_KEY, "1.0.0")

        stats = ensure_taxonomy_applied(repo, tax_v1, now=TS2)

        assert stats["noop"] is True
        assert stats["applied"] is False
        assert stats["processed"] == 0
        assert stats["labels_written"] == 0
        assert repo.get_labels("B000000001", "1.0.0") == []
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"

    def test_version_change_triggers_full_reclassify_and_keeps_locked(
        self, repo: Repository, tax_v1: Taxonomy, tax_v2: Taxonomy
    ) -> None:
        _add_product(repo, "B000000001", title=TITLE_LINEN)
        _add_product(repo, "B000000002", title=TITLE_FULL)
        first = ensure_taxonomy_applied(repo, tax_v1, now=TS1)
        assert first["reason"] == "first_run"
        repo.set_manual_labels("B000000002", "2.0.0", "material", ["cotton"], updated_at=TS1)
        # 旧版本（1.0.0）标签：linen 在 v1 下归 unknown
        assert _label_map(repo, "B000000001", "1.0.0")["material"] == ["unknown"]
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"

        stats = ensure_taxonomy_applied(repo, tax_v2, now=TS2)

        assert stats["applied"] is True
        assert stats["noop"] is False
        assert stats["reason"] == "version_changed"
        assert stats["previous_version"] == "1.0.0"
        assert stats["recorded"] is True
        assert stats["taxonomy_version"] == "2.0.0"
        assert stats["total"] == 2
        assert stats["processed"] == 2
        assert stats["failed"] == 0
        assert stats["locked_dimensions"] == 1
        # 新版本标签：linen 正确识别；B2 的 material 保留手动锁定
        assert _label_map(repo, "B000000001", "2.0.0")["material"] == ["linen"]
        assert _label_map(repo, "B000000002", "2.0.0")["material"] == ["cotton"]
        b2_locked = [row for row in _label_rows(repo, "B000000002", "2.0.0") if row["locked"] == 1]
        assert [(row["dimension"], row["label"]) for row in b2_locked] == [("material", "cotton")]
        # v1 历史标签行仍在，未被改写
        assert len(_label_rows(repo, "B000000001", "1.0.0")) == 3
        assert len(_label_rows(repo, "B000000002", "1.0.0")) == 5
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "2.0.0"

        # 再次用 v2 调用 → noop
        again = ensure_taxonomy_applied(repo, tax_v2, now=TS2)
        assert again["noop"] is True and again["applied"] is False
        assert again["reason"] == "up_to_date"

        # 回退到旧版本号同样按“版本变化”处理（重写旧版本自动标签，锁定仍保留）
        back = ensure_taxonomy_applied(repo, tax_v1, now=TS2)
        assert back["applied"] is True
        assert back["reason"] == "version_changed"
        assert back["previous_version"] == "2.0.0"
        assert _label_map(repo, "B000000001", "1.0.0")["material"] == ["unknown"]
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"

    def test_empty_database_records_version(self, repo: Repository, tax_v1: Taxonomy) -> None:
        stats = ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        assert stats["applied"] is True
        assert stats["recorded"] is True
        assert stats["reason"] == "first_run"
        assert stats["total"] == 0
        assert stats["processed"] == 0
        assert stats["labels_written"] == 0
        assert stats["failed"] == 0
        assert repo.get_state(TAXONOMY_APPLIED_KEY) == "1.0.0"

        assert ensure_taxonomy_applied(repo, tax_v1, now=TS2)["noop"] is True

    def test_failure_does_not_record_version_and_rerun_recovers(
        self, repo: Repository, tax_v1: Taxonomy, monkeypatch
    ) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)
        _add_product(repo, "B000000002", title=TITLE_PLAIN)
        original = repo.save_auto_labels

        def failing_for_second(asin, taxonomy_version, hits, *, updated_at=None):
            if asin == "B000000002":
                raise RuntimeError("disk full")
            return original(asin, taxonomy_version, hits, updated_at=updated_at)

        monkeypatch.setattr(repo, "save_auto_labels", failing_for_second)

        first = ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        assert first["applied"] is True
        assert first["noop"] is False
        assert first["recorded"] is False
        assert first["reason"] == "first_run"
        assert first["failed"] == 1
        assert first["processed"] == 1
        assert first["labels_written"] == 5
        assert first["errors"] == [{"asin": "B000000002", "error": "RuntimeError: disk full"}]
        # 未记录版本：下次启动会重新全量重分类，不会把未完成标记为完成
        assert taxonomy_applied_version(repo) is None
        assert repo.get_state(TAXONOMY_APPLIED_KEY) is None

        # 故障恢复后重跑：全量重分类（已成功的 B1 也会被重写），全部成功才记录
        monkeypatch.setattr(repo, "save_auto_labels", original)
        second = ensure_taxonomy_applied(repo, tax_v1, now=TS2)

        assert second["applied"] is True
        assert second["noop"] is False
        assert second["recorded"] is True
        assert second["reason"] == "first_run"  # 之前从未记录成功
        assert second["previous_version"] is None
        assert second["processed"] == 2
        assert second["failed"] == 0
        assert second["labels_written"] == 8
        assert _update_times(repo, "B000000001", "1.0.0") == {TS2}
        assert _update_times(repo, "B000000002", "1.0.0") == {TS2}
        assert taxonomy_applied_version(repo) == "1.0.0"

        third = ensure_taxonomy_applied(repo, tax_v1, now=TS2)
        assert third["noop"] is True
        assert third["applied"] is False

    def test_blank_taxonomy_version_is_rejected(self, repo: Repository, tax_v1: Taxonomy) -> None:
        tax_v1.version = "   "

        with pytest.raises(ValueError, match="taxonomy.version 不能为空"):
            ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        assert taxonomy_applied_version(repo) is None
        assert repo.get_labels("B000000001", "1.0.0") == []

    def test_returns_json_serialisable_stats(self, repo: Repository, tax_v1: Taxonomy) -> None:
        _add_product(repo, "B000000001", title=TITLE_FULL)

        stats = ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        assert json.loads(json.dumps(stats, ensure_ascii=False)) == stats
        for key in ("taxonomy_version", "previous_version", "applied", "noop", "reason", "recorded"):
            assert key in stats

    def test_app_state_row_visible_through_sqlite(self, repo: Repository, tax_v1: Taxonomy) -> None:
        ensure_taxonomy_applied(repo, tax_v1, now=TS1)

        rows = repo.conn.execute(
            "SELECT key, value FROM app_state WHERE key = 'taxonomy_applied_version'"
        ).fetchall()
        assert [(row["key"], row["value"]) for row in rows] == [("taxonomy_applied_version", "1.0.0")]
