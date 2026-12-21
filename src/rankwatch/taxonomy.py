"""Shower Curtain Radar 的标题分类规则引擎（taxonomy v1）。

规则本身全部放在 ``config/taxonomy.yaml``（唯一真源）；本模块只负责：

* 加载并校验配置（维度、标签、Python 正则可编译性）；
* 把正则按 ``re.IGNORECASE`` 预编译；
* 对亚马逊商品标题做确定性分类，产出 :class:`LabelHit` 列表。

五个维度与返回语义
------------------
================  ======  ================================================  ==========================
维度             选择    返回                                             无命中 / 空标题
================  ======  ================================================  ==========================
``form``         单选    首个命中的标签（按 YAML 顺序）                    ``unknown``（``evidence=None``）
``material``     单选    首个命中的标签（按 YAML 顺序）                    ``unknown``（``evidence=None``）
``style``        多选    全部命中的标签（按 YAML 顺序），第一个 primary     ``[]``
``features``     多选    全部命中的标签（按 YAML 顺序），第一个 primary     ``[]``
``size``         单选    首个命中的标签（按 YAML 顺序）                    ``unknown``（``evidence=None``）
================  ======  ================================================  ==========================

约定
----
* ``evidence`` 是原始标题里实际被某条规则匹配到的文本（``re.Match.group(0)``），原样保留大小写；
  每个标签取配置顺序中第一条命中的正则的匹配文本。
* 所有命中（含未命中时的 ``unknown`` 兜底）``confidence`` 统一为 :data:`DEFAULT_CONFIDENCE`；
  规则强度未分级，调用方若需区分请判断 ``evidence is None`` 或 ``label == "unknown"``。
* ``is_primary``：单选维度唯一返回的那一条为 ``True``（包括 ``unknown`` 兜底）；
  多选维度命中的第一条为 ``True``，其余为 ``False``；多选无命中时返回空列表。
* ``title`` 为 ``None``、空串或纯空白：单选返回 ``unknown``，多选返回 ``[]``。
* 标题是唯一的输入信号；规则是启发式的，已知局限见 ``docs/amazon-shower-curtain-rank-monitor-architecture.md``
  第 7 节与 ``tests/test_taxonomy.py`` 中的说明性用例。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

__all__ = [
    "DEFAULT_CONFIDENCE",
    "DEFAULT_PATH",
    "DEFAULT_TAXONOMY_PATH",
    "DimensionDef",
    "LabelHit",
    "LabelSpec",
    "Taxonomy",
    "TaxonomyConfigError",
    "UNKNOWN_LABEL",
    "load_taxonomy",
]

#: 默认配置路径：``<project>/config/taxonomy.yaml``（src/rankwatch/taxonomy.py → parents[2] = project 根）。
DEFAULT_TAXONOMY_PATH: Path = Path(__file__).resolve().parents[2] / "config" / "taxonomy.yaml"
#: 兼容别名。
DEFAULT_PATH: Path = DEFAULT_TAXONOMY_PATH

#: 所有规则命中共用的置信度（v1 不做规则强度分级）。
DEFAULT_CONFIDENCE: float = 0.9

#: 单选维度的兜底标签 key。
UNKNOWN_LABEL: str = "unknown"

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_REGEX_FLAGS = re.IGNORECASE


class TaxonomyConfigError(ValueError):
    """分类配置缺失、不是合法 YAML 或不符合 schema / 正则无法编译。"""


@dataclass(frozen=True)
class LabelSpec:
    """一个标签的定义。

    ``patterns`` 为 Python 正则字符串元组（大小写不敏感地编译）。
    单选维度的 ``unknown`` 标签 ``patterns`` 为空元组，仅作无命中兜底。
    """

    key: str
    name: str
    patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class DimensionDef:
    """一个维度的定义；``labels`` 的顺序即匹配优先级与返回顺序。"""

    key: str
    name: str
    multi: bool
    labels: tuple[LabelSpec, ...] = ()


@dataclass(frozen=True)
class LabelHit:
    """一次分类命中的结果。

    Attributes:
        dimension: 维度 key，如 ``"form"``。
        label: 标签 key，如 ``"waffle"`` 或兜底 ``"unknown"``。
        name: 标签中文名（来自 YAML）。
        evidence: 标题中实际匹配到的文本；``unknown`` 兜底为 ``None``。
        confidence: 置信度，v1 统一为 :data:`DEFAULT_CONFIDENCE`。
        is_primary: 是否该维度的主标签（单选唯一项 / 多选第一个命中）。
    """

    dimension: str
    label: str
    name: str
    evidence: str | None
    confidence: float = DEFAULT_CONFIDENCE
    is_primary: bool = False


class Taxonomy:
    """已校验、已编译的分类规则集合。通常用 :meth:`from_file` 构造。"""

    __slots__ = ("_compiled", "_dimensions", "_label_index", "_source", "_by_key", "version")

    def __init__(
        self,
        version: str,
        dimensions: tuple[DimensionDef, ...],
        compiled: Mapping[str, tuple[tuple[re.Pattern[str], ...], ...]],
        *,
        source: str | Path = "<memory>",
    ) -> None:
        self.version: str = version
        self._dimensions: tuple[DimensionDef, ...] = tuple(dimensions)
        self._by_key: dict[str, DimensionDef] = {d.key: d for d in self._dimensions}
        self._compiled: dict[str, tuple[tuple[re.Pattern[str], ...], ...]] = {
            k: tuple(v) for k, v in compiled.items()
        }
        # (dimension, label) -> 中文名，供 label_name() 使用。
        self._label_index: dict[tuple[str, str], str] = {
            (d.key, lab.key): lab.name for d in self._dimensions for lab in d.labels
        }
        self._source: str = str(source)

    # ------------------------------------------------------------------ 构造
    @classmethod
    def from_file(cls, path: Path | str | None = None) -> "Taxonomy":
        """从 YAML 文件加载分类配置。

        Args:
            path: 配置文件路径；``None`` 时使用项目内 ``config/taxonomy.yaml``。

        Raises:
            TaxonomyConfigError: 文件不可读、YAML 语法错误、schema 不合法或正则无法编译。
        """
        config_path = DEFAULT_TAXONOMY_PATH if path is None else Path(path)
        try:
            text = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise TaxonomyConfigError(f"无法读取分类配置 {config_path}: {exc}") from exc
        return cls.from_text(text, source=config_path)

    @classmethod
    def from_text(cls, text: str, *, source: str | Path = "<memory>") -> "Taxonomy":
        """从 YAML 文本加载分类配置（便于测试与内嵌使用）。"""
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise TaxonomyConfigError(f"分类配置不是合法 YAML（{source}）: {exc}") from exc
        return cls.from_dict(data, source=source)

    @classmethod
    def from_dict(cls, data: Any, *, source: str | Path = "<memory>") -> "Taxonomy":
        """从已解析的 YAML 数据（dict）构造并校验。"""
        if not isinstance(data, Mapping):
            raise TaxonomyConfigError(f"分类配置顶层必须是映射（{source}）")

        version = _require_str(data.get("version"), "version", source)
        if not _VERSION_RE.match(version):
            raise TaxonomyConfigError(
                f"version 必须形如 '1.0.0'，实际为 {version!r}（{source}）"
            )

        raw_dims = data.get("dimensions")
        if not isinstance(raw_dims, list) or not raw_dims:
            raise TaxonomyConfigError(f"dimensions 必须是非空列表（{source}）")

        dimensions: list[DimensionDef] = []
        compiled: dict[str, tuple[tuple[re.Pattern[str], ...], ...]] = {}
        seen_dims: set[str] = set()

        for dim_idx, raw_dim in enumerate(raw_dims):
            where = f"dimensions[{dim_idx}]"
            if not isinstance(raw_dim, Mapping):
                raise TaxonomyConfigError(f"{where} 必须是映射（{source}）")

            dim_key = _require_key(raw_dim.get("key"), f"{where}.key", source)
            if dim_key in seen_dims:
                raise TaxonomyConfigError(f"维度 key 重复: {dim_key!r}（{source}）")
            seen_dims.add(dim_key)

            dim_name = _require_str(raw_dim.get("name"), f"{where}.name", source)
            multi = raw_dim.get("multi")
            if not isinstance(multi, bool):
                raise TaxonomyConfigError(
                    f"维度 {dim_key!r} 的 multi 必须是布尔值 true/false（{source}）"
                )

            raw_labels = raw_dim.get("labels")
            if not isinstance(raw_labels, list) or not raw_labels:
                raise TaxonomyConfigError(
                    f"维度 {dim_key!r} 的 labels 必须是非空列表（{source}）"
                )

            labels: list[LabelSpec] = []
            compiled_labels: list[tuple[re.Pattern[str], ...]] = []
            seen_labels: set[str] = set()

            for lab_idx, raw_label in enumerate(raw_labels):
                lwhere = f"{where}.labels[{lab_idx}]"
                if not isinstance(raw_label, Mapping):
                    raise TaxonomyConfigError(f"{lwhere} 必须是映射（{source}）")

                lab_key = _require_key(raw_label.get("key"), f"{lwhere}.key", source)
                if lab_key in seen_labels:
                    raise TaxonomyConfigError(
                        f"维度 {dim_key!r} 内标签 key 重复: {lab_key!r}（{source}）"
                    )
                seen_labels.add(lab_key)
                lab_name = _require_str(raw_label.get("name"), f"{lwhere}.name", source)

                raw_patterns = raw_label.get("patterns", [])
                if raw_patterns is None:
                    raw_patterns = []
                if not isinstance(raw_patterns, list):
                    raise TaxonomyConfigError(
                        f"{lwhere}.patterns 必须是列表（{source}）"
                    )

                patterns: list[str] = []
                regexes: list[re.Pattern[str]] = []
                for pat_idx, pattern in enumerate(raw_patterns):
                    if not isinstance(pattern, str) or not pattern.strip():
                        raise TaxonomyConfigError(
                            f"{lwhere}.patterns[{pat_idx}] 必须是非空正则字符串（{source}）"
                        )
                    try:
                        regexes.append(re.compile(pattern, _REGEX_FLAGS))
                    except re.error as exc:
                        raise TaxonomyConfigError(
                            f"正则无法编译: 维度 {dim_key!r} 标签 {lab_key!r} "
                            f"patterns[{pat_idx}]={pattern!r}: {exc}（{source}）"
                        ) from exc
                    patterns.append(pattern)

                is_unknown = lab_key == UNKNOWN_LABEL
                if is_unknown and multi:
                    raise TaxonomyConfigError(
                        f"多选维度 {dim_key!r} 不允许设置 {UNKNOWN_LABEL!r} 标签"
                        f"（多选无命中返回空列表）（{source}）"
                    )
                if is_unknown:
                    if patterns:
                        raise TaxonomyConfigError(
                            f"维度 {dim_key!r} 的 {UNKNOWN_LABEL!r} 必须不带 patterns"
                            f"（它只是无命中兜底，不参与匹配）（{source}）"
                        )
                    if lab_idx != len(raw_labels) - 1:
                        raise TaxonomyConfigError(
                            f"维度 {dim_key!r} 的 {UNKNOWN_LABEL!r} 必须放在 labels 最后（{source}）"
                        )
                elif not patterns:
                    raise TaxonomyConfigError(
                        f"维度 {dim_key!r} 标签 {lab_key!r} 至少需要一条 pattern（{source}）"
                    )

                labels.append(LabelSpec(key=lab_key, name=lab_name, patterns=tuple(patterns)))
                compiled_labels.append(tuple(regexes))

            if not multi and labels[-1].key != UNKNOWN_LABEL:
                raise TaxonomyConfigError(
                    f"单选维度 {dim_key!r} 必须以 patterns 为空的 {UNKNOWN_LABEL!r} 标签结尾"
                    f"（{source}）"
                )

            dimensions.append(
                DimensionDef(key=dim_key, name=dim_name, multi=multi, labels=tuple(labels))
            )
            compiled[dim_key] = tuple(compiled_labels)

        return cls(version, tuple(dimensions), compiled, source=source)

    # ------------------------------------------------------------------ 只读访问
    def __repr__(self) -> str:
        return (
            f"Taxonomy(version={self.version!r}, dimensions="
            f"{[d.key for d in self._dimensions]}, source={self._source!r})"
        )

    @property
    def source(self) -> str:
        """配置来源（文件路径或 ``<memory>``）。"""
        return self._source

    def dimensions(self) -> list[DimensionDef]:
        """按配置顺序返回全部维度定义（返回新列表，元素不可变）。"""
        return list(self._dimensions)

    def dimension_def(self, key: str) -> DimensionDef:
        """按 key 取维度定义；未知 key 抛 :class:`KeyError`。"""
        try:
            return self._by_key[key]
        except KeyError:
            raise KeyError(
                f"未知分类维度: {key!r}；可用维度: {[d.key for d in self._dimensions]}"
            ) from None

    def label_name(self, dimension: str, label: str) -> str:
        """取标签中文名；维度或标签未知抛 :class:`KeyError`。"""
        dim = self.dimension_def(dimension)
        try:
            return self._label_index[(dim.key, label)]
        except KeyError:
            raise KeyError(
                f"维度 {dimension!r} 下没有标签 {label!r}；"
                f"可用标签: {[lab.key for lab in dim.labels]}"
            ) from None

    def label_keys(self, dimension: str) -> list[str]:
        """按配置顺序返回某维度的全部标签 key（单选含结尾的 ``unknown``）。"""
        return [lab.key for lab in self.dimension_def(dimension).labels]

    def all_labels(self) -> dict[str, list[str]]:
        """``{维度 key: [标签 key, ...]}``（保持配置顺序）。"""
        return {d.key: [lab.key for lab in d.labels] for d in self._dimensions}

    # ------------------------------------------------------------------ 分类
    def classify(self, title: str | None) -> dict[str, list[LabelHit]]:
        """对单个标题分类，返回 ``{维度 key: [LabelHit, ...]}``（维度顺序同配置）。

        * 单选维度（``multi=False``）：按标签配置顺序取第一个命中的标签；
          无命中 / 标题为 None / 空串 / 纯空白 → 返回唯一一条 ``unknown``
          （``name`` 为配置里的中文名，``evidence=None``，``is_primary=True``）。
        * 多选维度（``multi=True``）：返回全部命中的标签（配置顺序），第一个
          ``is_primary=True``；无命中 → ``[]``。

        Args:
            title: 商品标题；``None`` 表示缺失。

        Raises:
            TypeError: ``title`` 既不是 ``str`` 也不是 ``None``。
        """
        if title is not None and not isinstance(title, str):
            raise TypeError(f"title 必须是 str 或 None，实际为 {type(title).__name__}")

        result: dict[str, list[LabelHit]] = {}
        has_text = bool(title) and bool(title.strip())

        for dim in self._dimensions:
            regex_groups = self._compiled[dim.key]
            if dim.multi:
                hits: list[LabelHit] = []
                if has_text:
                    for lab, regexes in zip(dim.labels, regex_groups):
                        evidence = _first_match(regexes, title)  # type: ignore[arg-type]
                        if evidence is not None:
                            hits.append(
                                LabelHit(
                                    dimension=dim.key,
                                    label=lab.key,
                                    name=lab.name,
                                    evidence=evidence,
                                    confidence=DEFAULT_CONFIDENCE,
                                    is_primary=not hits,
                                )
                            )
                result[dim.key] = hits
                continue

            # 单选：按 YAML 顺序取第一个命中；unknown 的 patterns 为空，天然跳过。
            chosen: LabelHit | None = None
            if has_text:
                for lab, regexes in zip(dim.labels, regex_groups):
                    evidence = _first_match(regexes, title)  # type: ignore[arg-type]
                    if evidence is not None:
                        chosen = LabelHit(
                            dimension=dim.key,
                            label=lab.key,
                            name=lab.name,
                            evidence=evidence,
                            confidence=DEFAULT_CONFIDENCE,
                            is_primary=True,
                        )
                        break
            if chosen is None:
                unknown_label = dim.labels[-1]
                chosen = LabelHit(
                    dimension=dim.key,
                    label=unknown_label.key,
                    name=unknown_label.name,
                    evidence=None,
                    confidence=DEFAULT_CONFIDENCE,
                    is_primary=True,
                )
            result[dim.key] = [chosen]

        return result

    def classify_flat(self, title: str | None) -> dict[str, list[str]]:
        """``classify`` 的标签 key 版：``{维度 key: [标签 key, ...]}``，方便写库/汇总。"""
        return {
            dim_key: [hit.label for hit in hits]
            for dim_key, hits in self.classify(title).items()
        }

    def primary(self, title: str | None) -> dict[str, str | None]:
        """每个维度的主标签 key：单选即唯一项；多选为第一个命中，无命中为 ``None``。"""
        out: dict[str, str | None] = {}
        for dim_key, hits in self.classify(title).items():
            primary = next((h for h in hits if h.is_primary), None)
            out[dim_key] = primary.label if primary is not None else None
        return out


def load_taxonomy(path: Path | str | None = None) -> Taxonomy:
    """便捷函数：``Taxonomy.from_file(path)``。"""
    return Taxonomy.from_file(path)


def _first_match(regexes: tuple[re.Pattern[str], ...], title: str) -> str | None:
    """按顺序返回第一条命中的正则的匹配文本（``group(0)``）；无命中返回 ``None``。"""
    for regex in regexes:
        match = regex.search(title)
        if match is not None:
            return match.group(0)
    return None


def _require_str(value: Any, where: str, source: str | Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaxonomyConfigError(f"{where} 必须是非空字符串（{source}）")
    return value


def _require_key(value: Any, where: str, source: str | Path) -> str:
    key = _require_str(value, where, source)
    if not _KEY_RE.match(key):
        raise TaxonomyConfigError(
            f"{where} 必须匹配 ^[a-z][a-z0-9_]*$，实际为 {key!r}（{source}）"
        )
    return key
