"""Shower Curtain Radar —— taxonomy v1 规则引擎与 ``config/taxonomy.yaml`` 的测试。

覆盖范围
--------
* 接口：``Taxonomy.from_file`` / ``dimensions`` / ``dimension_def`` / ``label_name`` /
  ``classify`` / ``classify_flat`` / ``primary``；``LabelHit`` / ``DimensionDef`` / ``LabelSpec``。
* YAML schema：五个维度的 key、单选/多选、unknown 规则、标签全集、优先级顺序，以及所有
  patterns 能在测试时用 ``re.IGNORECASE`` 编译。
* 核心语义：空/None → 单选 unknown（evidence=None）、多选 []；单选按 YAML 顺序取首个命中；
  多选按 YAML 顺序返回全部命中且第一条 ``is_primary``；大小写不敏感且 evidence 保留原标题文本。
* 规则质量：4 条必须通过的标题；防误判（"Shower Curtain Set" 本身不等于 liner set；
  "No Hook" 不命中 with_hooks；waffle 优先于 cotton/polyester/fabric；waterproof 是 features
  而不是 plastic 材质；personalized_custom 优先；Christmas 只有在有 bath mat/rug/toilet lid
  或多件套证据时才判 bathroom_bundle）。
* 已知局限（v1 只看英文标题关键词的启发式取舍）见 ``test_documented_v1_limitations``。

运行：``shower-rank> .venv\\Scripts\\python.exe -m pytest tests/test_taxonomy.py -q``
"""
from __future__ import annotations

import dataclasses
import re
import sys
import time
from pathlib import Path

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rankwatch.taxonomy import (  # noqa: E402
    DEFAULT_CONFIDENCE,
    DEFAULT_TAXONOMY_PATH,
    UNKNOWN_LABEL,
    DimensionDef,
    LabelHit,
    LabelSpec,
    Taxonomy,
    TaxonomyConfigError,
    load_taxonomy,
)

DIM_KEYS = ["form", "material", "style", "features", "size"]
SINGLE_DIMS = ("form", "material", "size")
MULTI_DIMS = ("style", "features")

REQUIRED_LABEL_KEYS = {
    "form": {
        "single_curtain",
        "curtain_liner_set",
        "bathroom_bundle",
        "liner_only",
        "curtain_hooks_accessories",
        "unknown",
    },
    "material": {
        "waffle",
        "linen_flax",
        "tufted_textured",
        "chenille",
        "cotton",
        "polyester_microfiber",
        "vinyl_peva",
        "waterproof_plastic",
        "mesh",
        "bamboo",
        "satin_silk",
        "sheer",
        "other",
        "unknown",
    },
    "style": {
        "solid_neutral",
        "stripe_plaid_geo",
        "floral_botanical",
        "coastal_tropical",
        "cartoon_kids",
        "boho_farmhouse",
        "vintage_retro",
        "luxury_modern",
        "holiday_seasonal",
        "personalized_custom",
    },
    "features": {
        "no_hook_ringless",
        "snap_in_liner",
        "mesh_top_window",
        "weighted_hem_magnets",
        "water_repellent",
        "quick_dry",
        "washable",
        "with_hooks",
        "clear_window_see_through",
        "pocket_organizer",
        "anti_mold",
    },
    "size": {
        "standard_72x72",
        "long_72x78",
        "extra_long_72x84",
        "wide_72x75",
        "extra_wide_108x72",
        "stall_48x72",
        "other",
        "unknown",
    },
}

# ---- 4 条 must-pass 标题（与 task-3 / 设计文档第 7 节逐字一致） -------------------------------
MUST_PASS_DYNAMENE = (
    'Dynamene Waffle Shower Curtain 256 GSM Heavy Duty Fabric 72"x72" White | '
    "Thick Textured Cloth, Weighted Hem, Water Repellent Washable, "
    "Hotel Luxury Polyester Shower Curtain Set for Bathroom 12 Hooks"
)
MUST_PASS_RINGLESS = (
    "Ringless Chevron Tufted Fabric Shower Curtain Set, White, Boho, "
    '72"x75" | Snap in Liner, 3 in 1 Set, Mesh Top Window, Magnetic Hem, '
    "Washable & Waterproof, Hotel Quality"
)
MUST_PASS_CHRISTMAS = (
    "4 Piece Christmas Shower Curtain Set with Non-Slip Rugs, Toilet Lid Cover and Bath Mat"
)
MUST_PASS_CUSTOM = "Custom Shower Curtain with Photo, Personalized Picture"


@pytest.fixture(scope="module")
def tax() -> Taxonomy:
    """从默认路径加载一次分类器供全部用例复用（只读）。"""
    return Taxonomy.from_file()


def _labels(tax: Taxonomy, title: str | None, dim: str) -> list[str]:
    return [h.label for h in tax.classify(title)[dim]]


def _flat(tax: Taxonomy, title: str | None) -> dict[str, list[str]]:
    return tax.classify_flat(title)


def _features_of(tax: Taxonomy, title: str) -> set[str]:
    return set(_labels(tax, title, "features"))


def _hit(tax: Taxonomy, title: str, dim: str, label: str) -> LabelHit:
    for h in tax.classify(title)[dim]:
        if h.label == label:
            return h
    raise AssertionError(f"{dim} 未命中 {label!r}: {title!r}")


def _assert_result_invariants(tax: Taxonomy, title: str, result: dict[str, list[LabelHit]]) -> None:
    """任何标题的 classify 结果都必须满足的契约。"""
    assert list(result.keys()) == DIM_KEYS
    title_lower = title.lower()
    for dim in DIM_KEYS:
        hits = result[dim]
        ddef = tax.dimension_def(dim)
        assert isinstance(hits, list)
        for h in hits:
            assert isinstance(h, LabelHit)
            assert h.dimension == dim
            assert h.name == tax.label_name(dim, h.label)
            assert isinstance(h.confidence, float) and 0.0 < h.confidence <= 1.0
            assert isinstance(h.is_primary, bool)
            if h.evidence is None:
                # 只有 unknown 兜底可以没有 evidence
                assert h.label == UNKNOWN_LABEL, (dim, h)
            else:
                assert isinstance(h.evidence, str) and h.evidence
                # evidence 是原标题里真实出现过的文本（大小写不敏感包含）
                assert h.evidence.lower() in title_lower, (dim, h)
        if ddef.multi:
            assert all(h.label != UNKNOWN_LABEL for h in hits), (dim, hits)
            assert [h.is_primary for h in hits] == [i == 0 for i in range(len(hits))]
        else:
            assert len(hits) == 1, (dim, hits)
            assert hits[0].is_primary is True
            if hits[0].label == UNKNOWN_LABEL:
                assert hits[0].evidence is None
            else:
                assert hits[0].evidence is not None


# =====================================================================================
# 1. 加载、schema 与接口
# =====================================================================================
class TestLoadingAndSchema:
    def test_default_path_version_and_source(self, tax: Taxonomy) -> None:
        assert DEFAULT_TAXONOMY_PATH == PROJECT_ROOT / "config" / "taxonomy.yaml"
        assert DEFAULT_TAXONOMY_PATH.is_file()
        assert tax.version == "1.0.0"
        assert tax.source == str(DEFAULT_TAXONOMY_PATH)
        assert DEFAULT_CONFIDENCE == pytest.approx(0.9)

    def test_from_file_variants_and_load_taxonomy(self, tax: Taxonomy) -> None:
        loaded = [
            Taxonomy.from_file(),
            Taxonomy.from_file(str(DEFAULT_TAXONOMY_PATH)),
            Taxonomy.from_file(DEFAULT_TAXONOMY_PATH),
        ]
        probe = MUST_PASS_RINGLESS
        for other in loaded:
            assert isinstance(other, Taxonomy)
            assert other.version == tax.version
            assert [d.key for d in other.dimensions()] == DIM_KEYS
            assert other.classify_flat(probe) == tax.classify_flat(probe)
        helper = load_taxonomy()
        assert isinstance(helper, Taxonomy)
        assert helper.version == tax.version
        assert load_taxonomy(str(DEFAULT_TAXONOMY_PATH)).version == tax.version

    def test_default_path_is_independent_of_cwd(
        self, tax: Taxonomy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 默认路径基于 __file__ 定位项目 config 目录，不受当前工作目录影响。
        monkeypatch.chdir(tmp_path)
        other = Taxonomy.from_file()
        assert other.version == tax.version
        assert other.source == str(DEFAULT_TAXONOMY_PATH)

    def test_dimensions_schema_and_readonly_helpers(self, tax: Taxonomy) -> None:
        dims = tax.dimensions()
        assert isinstance(dims, list)
        assert [d.key for d in dims] == DIM_KEYS
        assert [d.multi for d in dims] == [False, False, True, True, False]

        # 每次返回新的 list（调用方改它不影响分类器）
        scratch = tax.dimensions()
        scratch.clear()
        assert [d.key for d in tax.dimensions()] == DIM_KEYS

        for dim in dims:
            assert isinstance(dim, DimensionDef)
            assert isinstance(dim.name, str) and dim.name
            assert isinstance(dim.labels, tuple) and dim.labels
            keys = [lab.key for lab in dim.labels]
            assert len(keys) == len(set(keys)), dim.key
            for lab in dim.labels:
                assert isinstance(lab, LabelSpec)
                assert isinstance(lab.name, str) and lab.name
                assert isinstance(lab.patterns, tuple)
                assert all(isinstance(p, str) and p for p in lab.patterns)

            unknown_labels = [lab for lab in dim.labels if lab.key == UNKNOWN_LABEL]
            if dim.multi:
                assert unknown_labels == []
                assert all(lab.patterns for lab in dim.labels)
            else:
                assert len(unknown_labels) == 1
                assert dim.labels[-1].key == UNKNOWN_LABEL
                assert unknown_labels[0].patterns == ()
                assert all(lab.patterns for lab in dim.labels[:-1])

        # dimension_def
        form = tax.dimension_def("form")
        assert isinstance(form, DimensionDef)
        assert (form.key, form.multi) == ("form", False)
        assert tax.dimension_def("features").multi is True
        assert tax.dimension_def("style").labels == tax.dimension_def("style").labels
        with pytest.raises(KeyError):
            tax.dimension_def("colour")

        # label_name
        assert tax.label_name("form", "single_curtain") == "单幅浴帘"
        assert tax.label_name("form", UNKNOWN_LABEL) == "未知形态"
        assert tax.label_name("material", "waffle") == "华夫格"
        assert tax.label_name("material", UNKNOWN_LABEL) == "未知材质"
        assert tax.label_name("features", "with_hooks") == "含挂钩"
        with pytest.raises(KeyError):
            tax.label_name("form", "not_a_label")
        with pytest.raises(KeyError):
            tax.label_name("not_a_dim", "single_curtain")

    def test_required_label_keys_and_priority_order(self, tax: Taxonomy) -> None:
        for dim, expected_keys in REQUIRED_LABEL_KEYS.items():
            got = [lab.key for lab in tax.dimension_def(dim).labels]
            assert set(got) == expected_keys, dim
            assert len(got) == len(expected_keys), dim
            if dim in SINGLE_DIMS:
                assert got[-1] == UNKNOWN_LABEL
        assert set(REQUIRED_LABEL_KEYS) == set(DIM_KEYS)

        # 单选维度：YAML 标签顺序 = 命中优先级
        form = [lab.key for lab in tax.dimension_def("form").labels]
        assert (
            form.index("bathroom_bundle")
            < form.index("curtain_liner_set")
            < form.index("liner_only")
            < form.index("single_curtain")
            < form.index("curtain_hooks_accessories")
            < form.index("unknown")
        )
        material = [lab.key for lab in tax.dimension_def("material").labels]
        assert material[0] == "waffle"  # 特化材质优先于泛化纤维
        for higher, lower in [
            ("waffle", "tufted_textured"),
            ("tufted_textured", "linen_flax"),
            ("linen_flax", "sheer"),
            ("sheer", "mesh"),
            ("mesh", "vinyl_peva"),
            ("vinyl_peva", "cotton"),
            ("cotton", "polyester_microfiber"),
            ("polyester_microfiber", "waterproof_plastic"),
            ("waterproof_plastic", "other"),
            ("other", "unknown"),
        ]:
            assert material.index(higher) < material.index(lower), (higher, lower)

        size = [lab.key for lab in tax.dimension_def("size").labels]
        assert size[-1] == "unknown"
        for key in (
            "standard_72x72",
            "long_72x78",
            "extra_long_72x84",
            "wide_72x75",
            "extra_wide_108x72",
            "stall_48x72",
            "other",
        ):
            assert key in size

    def test_raw_yaml_structure_and_patterns_compile(self, tax: Taxonomy) -> None:
        """直接读 YAML、在测试里编译每条 pattern（大小写不敏感），并与引擎结果对齐。"""
        raw = yaml.safe_load(DEFAULT_TAXONOMY_PATH.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        assert raw["version"] == tax.version
        raw_dims = raw["dimensions"]
        assert [d["key"] for d in raw_dims] == DIM_KEYS
        for raw_dim in raw_dims:
            assert {"key", "name", "multi", "labels"} <= set(raw_dim)
            assert isinstance(raw_dim["multi"], bool)
            assert raw_dim["name"]
            for raw_label in raw_dim["labels"]:
                assert {"key", "name", "patterns"} <= set(raw_label)
                assert isinstance(raw_label["patterns"], list)
                for pattern in raw_label["patterns"]:
                    assert isinstance(pattern, str) and pattern
                    compiled = re.compile(pattern, re.IGNORECASE)
                    assert isinstance(compiled, re.Pattern)
                    # 能实际执行 search（不是只过语法）
                    compiled.search("shower curtain 72x72 white")
        # 引擎加载后的 patterns 与原始 YAML 完全一致
        assert [
            (d.key, [(lab.key, list(lab.patterns)) for lab in d.labels]) for d in tax.dimensions()
        ] == [
            (
                d["key"],
                [(lab["key"], list(lab["patterns"])) for lab in d["labels"]],
            )
            for d in raw_dims
        ]

    def test_dataclasses_are_frozen_with_expected_fields(self) -> None:
        h = LabelHit(
            dimension="form", label="single_curtain", name="单幅浴帘", evidence="Shower Curtain"
        )
        assert h.confidence == DEFAULT_CONFIDENCE == pytest.approx(0.9)
        assert h.is_primary is False
        assert dataclasses.is_dataclass(h)
        assert [f.name for f in dataclasses.fields(LabelHit)] == [
            "dimension",
            "label",
            "name",
            "evidence",
            "confidence",
            "is_primary",
        ]
        assert h == LabelHit(
            dimension="form", label="single_curtain", name="单幅浴帘", evidence="Shower Curtain"
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            h.label = "x"  # type: ignore[misc]
        h2 = LabelHit(
            dimension="style",
            label="boho_farmhouse",
            name="波西米亚/农舍",
            evidence="Boho",
            confidence=0.75,
            is_primary=True,
        )
        assert h2.confidence == 0.75 and h2.is_primary is True
        h3 = LabelHit(dimension="size", label="unknown", name="未知尺寸", evidence=None)
        assert h3.evidence is None and h3.confidence == DEFAULT_CONFIDENCE

        spec = LabelSpec(key="k", name="N", patterns=("a",))
        assert spec.patterns == ("a",)
        assert LabelSpec(key="k", name="N").patterns == ()
        with pytest.raises(dataclasses.FrozenInstanceError):
            spec.key = "z"  # type: ignore[misc]
        dimdef = DimensionDef(key="d", name="D", multi=True, labels=(spec,))
        assert dimdef.labels == (spec,)
        assert DimensionDef(key="d", name="D", multi=True).labels == ()
        with pytest.raises(dataclasses.FrozenInstanceError):
            dimdef.multi = False  # type: ignore[misc]


# =====================================================================================
# 2. 核心分类语义
# =====================================================================================
class TestCoreSemantics:
    @pytest.mark.parametrize("title", [None, "", "   ", "\t\n  "])
    def test_empty_or_none_title_returns_unknown_and_empty(self, tax: Taxonomy, title) -> None:
        result = tax.classify(title)
        _assert_result_invariants(tax, title or "", result)
        for dim in SINGLE_DIMS:
            hits = result[dim]
            assert [h.label for h in hits] == [UNKNOWN_LABEL]
            assert hits[0].evidence is None
            assert hits[0].is_primary is True
            assert hits[0].name == tax.label_name(dim, UNKNOWN_LABEL)
            assert hits[0].confidence == DEFAULT_CONFIDENCE
        for dim in MULTI_DIMS:
            assert result[dim] == []
        assert tax.classify_flat(title) == {
            "form": ["unknown"],
            "material": ["unknown"],
            "style": [],
            "features": [],
            "size": ["unknown"],
        }
        assert tax.primary(title) == {
            "form": "unknown",
            "material": "unknown",
            "style": None,
            "features": None,
            "size": "unknown",
        }

    @pytest.mark.parametrize("bad_title", [123, 1.5, b"shower curtain", ["shower"], {"a": 1}])
    def test_non_string_title_raises_type_error(self, tax: Taxonomy, bad_title) -> None:
        with pytest.raises(TypeError) as excinfo:
            tax.classify(bad_title)  # type: ignore[arg-type]
        assert "str" in str(excinfo.value)

    @pytest.mark.parametrize(
        "title",
        [
            "Home Goods, 2 Pack, Assorted",
            "Acme Widget, 3 Pack",
            "Stainless Steel Towel Bar, 24 Inch, Silver",
        ],
    )
    def test_unmatched_title_falls_back_to_unknown(self, tax: Taxonomy, title: str) -> None:
        result = tax.classify(title)
        _assert_result_invariants(tax, title, result)
        assert {d: [h.label for h in hits] for d, hits in result.items()} == {
            "form": ["unknown"],
            "material": ["unknown"],
            "style": [],
            "features": [],
            "size": ["unknown"],
        }
        for dim in SINGLE_DIMS:
            hit = result[dim][0]
            assert hit.evidence is None
            assert hit.name == tax.label_name(dim, UNKNOWN_LABEL)
            assert hit.is_primary is True
        assert tax.classify_flat(title) == {
            "form": ["unknown"],
            "material": ["unknown"],
            "style": [],
            "features": [],
            "size": ["unknown"],
        }
        assert tax.primary(title) == {
            "form": "unknown",
            "material": "unknown",
            "style": None,
            "features": None,
            "size": "unknown",
        }

    @pytest.mark.parametrize(
        "title",
        [
            MUST_PASS_DYNAMENE,
            MUST_PASS_RINGLESS,
            MUST_PASS_CHRISTMAS,
            MUST_PASS_CUSTOM,
            "Shower Curtain Set, 72x72, White",
            "Waffle Cotton Shower Curtain, 72x72",
            "No Hook Shower Curtain, 72x72, White | Waterproof, Washable",
            "Shower Curtain Hooks, 12 Pcs, Rustproof",
            "Shower Curtain Liner, 72x72, White",
            "Christmas Shower Curtain with Toilet Lid Cover and Bath Mat",
            "Custom Christmas Shower Curtain, 72x72",
            "Shower Curtain with Sheer Top Window, 72x72",
        ],
    )
    def test_result_invariants_and_helper_consistency(self, tax: Taxonomy, title: str) -> None:
        result = tax.classify(title)
        _assert_result_invariants(tax, title, result)

        flat = tax.classify_flat(title)
        assert flat == {d: [h.label for h in hits] for d, hits in result.items()}
        assert list(flat.keys()) == DIM_KEYS

        primary = tax.primary(title)
        assert primary == {
            d: (hits[0].label if hits else None) for d, hits in result.items()
        }

        # confidence 全维度统一（v1 未做规则强度分级）
        for dim in DIM_KEYS:
            for h in result[dim]:
                assert h.confidence == pytest.approx(DEFAULT_CONFIDENCE)

    def test_case_insensitive_matching_keeps_original_evidence(self, tax: Taxonomy) -> None:
        title = (
            'DYNAMENE WAFFLE SHOWER CURTAIN 72"X72" WHITE | '
            "WEIGHTED HEM, WATER REPELLENT WASHABLE 12 HOOKS"
        )
        result = tax.classify(title)
        _assert_result_invariants(tax, title, result)
        assert [h.label for h in result["form"]] == ["single_curtain"]
        assert [h.label for h in result["material"]] == ["waffle"]
        assert [h.label for h in result["style"]] == ["solid_neutral"]
        assert [h.label for h in result["features"]] == [
            "weighted_hem_magnets",
            "water_repellent",
            "washable",
            "with_hooks",
        ]
        assert [h.label for h in result["size"]] == ["standard_72x72"]
        # evidence 保留原标题的大小写/引号等原始写法
        assert _hit(tax, title, "form", "single_curtain").evidence == "SHOWER CURTAIN"
        assert _hit(tax, title, "material", "waffle").evidence == "WAFFLE"
        assert _hit(tax, title, "style", "solid_neutral").evidence == "WHITE"
        assert _hit(tax, title, "features", "weighted_hem_magnets").evidence == "WEIGHTED"
        assert _hit(tax, title, "features", "water_repellent").evidence == "WATER REPELLENT"
        assert _hit(tax, title, "features", "with_hooks").evidence == "12 HOOKS"
        assert _hit(tax, title, "size", "standard_72x72").evidence == '72"X72"'

        lower = "waffle shower curtain, white, 72x72, weighted hem"
        assert tax.classify_flat(lower) == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral"],
            "features": ["weighted_hem_magnets"],
            "size": ["standard_72x72"],
        }
        assert _hit(tax, lower, "material", "waffle").evidence == "waffle"
        assert _hit(tax, lower, "size", "standard_72x72").evidence == "72x72"

    def test_multi_select_returns_yaml_order_not_text_order(self, tax: Taxonomy) -> None:
        # 文本出现顺序：Anti-Mold → Quick Dry → Washable → Waterproof → Boho → Floral → White
        # 但返回顺序必须是 YAML 配置顺序（style: solid→floral→boho；features: water→quick→washable→anti_mold）
        title = "Anti-Mold, Quick Dry, Washable, Waterproof, Boho, Floral, White Shower Curtain"
        result = tax.classify(title)
        _assert_result_invariants(tax, title, result)
        assert [h.label for h in result["style"]] == [
            "solid_neutral",
            "floral_botanical",
            "boho_farmhouse",
        ]
        assert [h.label for h in result["features"]] == [
            "water_repellent",
            "quick_dry",
            "washable",
            "anti_mold",
        ]
        assert [h.is_primary for h in result["style"]] == [True, False, False]
        assert [h.is_primary for h in result["features"]] == [True, False, False, False]
        assert [h.evidence for h in result["style"]] == ["White", "Floral", "Boho"]
        assert [h.evidence for h in result["features"]] == [
            "Waterproof",
            "Quick Dry",
            "Washable",
            "Anti-Mold",
        ]
        assert tax.primary(title)["style"] == "solid_neutral"
        assert tax.primary(title)["features"] == "water_repellent"

        # 文本顺序换过来，结果顺序不变
        reordered = "Boho, Floral, White Shower Curtain, Anti-Mold, Quick Dry, Washable, Waterproof"
        assert tax.classify_flat(reordered)["style"] == [
            "solid_neutral",
            "floral_botanical",
            "boho_farmhouse",
        ]
        assert tax.classify_flat(reordered)["features"] == [
            "water_repellent",
            "quick_dry",
            "washable",
            "anti_mold",
        ]


# =====================================================================================
# 3. 四条 must-pass（来自 task-3 / 设计文档第 7 节）
# =====================================================================================
class TestMustPassTitles:
    def test_must_pass_1_dynamene_waffle(self, tax: Taxonomy) -> None:
        title = MUST_PASS_DYNAMENE
        flat = tax.classify_flat(title)
        _assert_result_invariants(tax, title, tax.classify(title))
        assert flat == {
            "form": ["single_curtain"],
            "material": ["waffle"],
            "style": ["solid_neutral", "luxury_modern"],
            "features": ["weighted_hem_magnets", "water_repellent", "washable", "with_hooks"],
            "size": ["standard_72x72"],
        }
        # 显式核对任务要求的每一项
        assert _labels(tax, title, "form") == ["single_curtain"]
        assert _labels(tax, title, "material") == ["waffle"]  # 尽管后面还有 Polyester/Fabric
        assert "solid_neutral" in _labels(tax, title, "style")
        assert {
            "weighted_hem_magnets",
            "water_repellent",
            "washable",
            "with_hooks",
        } <= _features_of(tax, title)
        assert _labels(tax, title, "size") == ["standard_72x72"]
        assert _hit(tax, title, "features", "with_hooks").evidence == "12 Hooks"
        assert _hit(tax, title, "features", "weighted_hem_magnets").evidence == "Weighted"
        assert _hit(tax, title, "size", "standard_72x72").evidence == '72"x72"'
        assert _hit(tax, title, "style", "solid_neutral").evidence == "White"

    def test_must_pass_2_ringless_chevron_tufted(self, tax: Taxonomy) -> None:
        title = MUST_PASS_RINGLESS
        flat = tax.classify_flat(title)
        _assert_result_invariants(tax, title, tax.classify(title))
        assert flat == {
            "form": ["curtain_liner_set"],
            "material": ["tufted_textured"],
            "style": ["solid_neutral", "stripe_plaid_geo", "boho_farmhouse", "luxury_modern"],
            "features": [
                "no_hook_ringless",
                "snap_in_liner",
                "mesh_top_window",
                "weighted_hem_magnets",
                "water_repellent",
                "washable",
            ],
            "size": ["wide_72x75"],
        }
        assert flat["form"] == ["curtain_liner_set"]  # 3 in 1 / Snap in Liner 证据
        assert flat["material"] == ["tufted_textured"]  # Tufted 优先于 Fabric
        for style_label in ("stripe_plaid_geo", "solid_neutral", "boho_farmhouse"):
            assert style_label in flat["style"]
        assert {
            "no_hook_ringless",
            "snap_in_liner",
            "mesh_top_window",
            "weighted_hem_magnets",
            "water_repellent",
            "washable",
        } <= set(flat["features"])
        assert _hit(tax, title, "form", "curtain_liner_set").evidence == "3 in 1"
        assert _hit(tax, title, "material", "tufted_textured").evidence == "Tufted"
        assert _hit(tax, title, "style", "stripe_plaid_geo").evidence == "Chevron"
        assert _hit(tax, title, "style", "boho_farmhouse").evidence == "Boho"
        assert _hit(tax, title, "features", "no_hook_ringless").evidence == "Ringless"
        assert _hit(tax, title, "features", "snap_in_liner").evidence == "Snap in"
        assert _hit(tax, title, "features", "weighted_hem_magnets").evidence == "Magnetic Hem"
        # 题面写 72"x75"：必须归类为宽幅 72x75 而不是默认 72x72
        assert _hit(tax, title, "size", "wide_72x75").evidence == '72"x75"'

    def test_must_pass_3_4_piece_christmas_bundle(self, tax: Taxonomy) -> None:
        title = MUST_PASS_CHRISTMAS
        flat = tax.classify_flat(title)
        _assert_result_invariants(tax, title, tax.classify(title))
        assert flat == {
            "form": ["bathroom_bundle"],
            "material": ["unknown"],
            "style": ["holiday_seasonal"],
            "features": [],
            "size": ["unknown"],
        }
        assert flat["form"] == ["bathroom_bundle"]  # 4 Piece + Rugs/Toilet Lid Cover/Bath Mat
        assert _hit(tax, title, "form", "bathroom_bundle").evidence == "4 Piece"
        assert flat["style"] == ["holiday_seasonal"]
        assert _hit(tax, title, "style", "holiday_seasonal").evidence == "Christmas"
        # 没提尺寸 → size unknown（evidence None）
        assert tax.classify(title)["size"][0].evidence is None

    def test_must_pass_4_custom_photo(self, tax: Taxonomy) -> None:
        title = MUST_PASS_CUSTOM
        flat = tax.classify_flat(title)
        _assert_result_invariants(tax, title, tax.classify(title))
        assert flat == {
            "form": ["single_curtain"],
            "material": ["unknown"],
            "style": ["personalized_custom"],
            "features": [],
            "size": ["unknown"],
        }
        assert flat["form"] == ["single_curtain"]
        assert flat["style"] == ["personalized_custom"]
        assert tax.primary(title)["style"] == "personalized_custom"
        assert _hit(tax, title, "style", "personalized_custom").evidence == "Custom"


# =====================================================================================
# 4. 规则质量：防误判与覆盖
# =====================================================================================
class TestRuleQuality:
    # ---- form -------------------------------------------------------------------
    @pytest.mark.parametrize(
        "title",
        [
            "Shower Curtain Set, 72x72, White",
            "Shower Curtain Set with Hooks, 72x72",
            "Shower Curtain Set for Bathroom",
            "Shower Curtain Set with No Liner",
            "Shower Curtain with No Liner",
            "Shower Curtain, 72x72, White",
        ],
    )
    def test_shower_curtain_set_alone_is_not_curtain_liner_set(
        self, tax: Taxonomy, title: str
    ) -> None:
        assert _labels(tax, title, "form") == ["single_curtain"], title

    @pytest.mark.parametrize(
        ("title", "expected_form"),
        [
            ("Shower Curtain and Liner Set", "curtain_liner_set"),
            ("Shower Curtain and Liner Set, 72x72, White", "curtain_liner_set"),
            ("Shower Curtain Set with Liner, 72x72, White", "curtain_liner_set"),
            ("Shower Curtain Set with Snap in Liner", "curtain_liner_set"),
            ("Shower Curtain with Snap in Liner, 72x72", "curtain_liner_set"),
            ("3 in 1 Shower Curtain Set", "curtain_liner_set"),
            ("2 Piece Shower Curtain and Liner Set", "curtain_liner_set"),
            ("2 Piece Shower Curtain & Liner Set, 72x72", "curtain_liner_set"),
            ("Shower Curtain with Removable Liner, 72x72", "curtain_liner_set"),
            ("Shower Curtain with Waterproof Fabric Liner, 72x72", "curtain_liner_set"),
            ("Shower Curtain with Liner Included, 72x72", "curtain_liner_set"),
            ("Shower Liner and Curtain Set, 72x72", "curtain_liner_set"),
            ("Shower Curtain Liner, 72x72, White", "liner_only"),
            ("Shower Curtain Liner and 12 Hooks, 72x72", "liner_only"),
            ("2 Pcs Shower Curtain Liner, 72x72, White", "liner_only"),
            # “3 Piece Shower Curtain Set with Liner” 是帘+衬里套装，不是 bathroom bundle
            ("3 Piece Shower Curtain Set with Liner", "curtain_liner_set"),
        ],
    )
    def test_liner_set_and_liner_only_positive_evidence(
        self, tax: Taxonomy, title: str, expected_form: str
    ) -> None:
        assert _labels(tax, title, "form") == [expected_form]
        _assert_result_invariants(tax, title, tax.classify(title))

    @pytest.mark.parametrize(
        "title",
        [
            "Shower Curtain Hooks, 12 Pcs, Rustproof",
            "12 Pcs Shower Curtain Hooks, Rustproof",
            "4 Pcs Shower Curtain Hooks",
            "Shower Curtain Hooks with 12 Pieces",
            "Shower Curtain Weights, 4 Pcs",
            "Shower Curtain Rings, 12 Pack",
            "Shower Curtain Rod, 72 Inch, Black",
            "Powerful Anti-Billowing Magnetic Shower Curtain Weights for Splash-Free Bath Experience",
        ],
    )
    def test_curtain_hooks_accessories(self, tax: Taxonomy, title: str) -> None:
        assert _labels(tax, title, "form") == ["curtain_hooks_accessories"], title
        assert "with_hooks" not in _features_of(tax, title), title

    @pytest.mark.parametrize(
        "title",
        [
            "4 Pcs Shower Curtain Set with Non-Slip Rugs, Toilet Lid Cover and Bath Mat",
            "4 Pcs Shower Curtain Set with 12 Shower Curtain Hooks",
            "4 Pcs Shower Curtain Set with Rugs and 12 Shower Curtain Hooks",
            "3 Piece Shower Curtain Set with Rug",
            MUST_PASS_CHRISTMAS,
        ],
    )
    def test_bathroom_bundle_beats_liner_set_and_single(self, tax: Taxonomy, title: str) -> None:
        assert _labels(tax, title, "form") == ["bathroom_bundle"], title
        _assert_result_invariants(tax, title, tax.classify(title))

    def test_bundle_set_with_hooks_keeps_bonus_features(self, tax: Taxonomy) -> None:
        both = "4 Pcs Shower Curtain Set with Rugs and 12 Shower Curtain Hooks"
        assert "with_hooks" in _features_of(tax, both)
        assert "water_repellent" not in _features_of(tax, both)
        # 挂钩在 “with Rugs and 12 ...” 中也要识别
        hooks_only = "4 Pcs Shower Curtain Set with 12 Shower Curtain Hooks"
        assert "with_hooks" in _features_of(tax, hooks_only)

    # ---- with_hooks 负例 / 正例 --------------------------------------------------
    @pytest.mark.parametrize(
        "title",
        [
            "No Hook Shower Curtain, 72x72, White",
            "No Hooks Shower Curtain, 72x72",
            "Hook-Free Shower Curtain, 72x72",
            "Hookless Shower Curtain, 72x72",
            "Shower Curtain with No Hooks, 72x72",
            "Shower Curtain with No Hook, 72x72",
            "Shower Curtain, No Hooks Needed, 72x72",
            "Shower Curtain, Hooks Not Included, 72x72",
            "Shower Curtain, 12 Holes, 72x72, White",
            "Shower Curtain, 71x74, White",
            "Shower Curtain, 72x72, White",
            "Shower Curtain Set, 72x72, White",
            "Shower Curtain Hooks, 12 Pcs, Rustproof",
            "Shower Curtain Hooks Not Included, 72x72",
            "Shower Curtain with Hooks Not Included, 72x72",
        ],
    )
    def test_with_hooks_negative_cases(self, tax: Taxonomy, title: str) -> None:
        assert "with_hooks" not in _features_of(tax, title), title

    @pytest.mark.parametrize(
        "title",
        [
            "Shower Curtain with Hooks Included, 72x72",
            "Shower Curtain with 12 Hooks Included, 72x72",
            "Shower Curtain, 12 Hooks, 72x72, White",
            "Shower Curtain with 12 Metal Hooks, 72x72",
            "Shower Curtain with 12 Shower Curtain Hooks, 72x72",
            "Shower Curtain with 12 Drain Holes and 12 Hooks, 72x72",
        ],
    )
    def test_with_hooks_positive_cases(self, tax: Taxonomy, title: str) -> None:
        assert "with_hooks" in _features_of(tax, title), title

    def test_no_hook_ringless_feature(self, tax: Taxonomy) -> None:
        for title in [
            "No Hook Shower Curtain, 72x72, White",
            "No Hooks Shower Curtain, 72x72",
            "Hookless Shower Curtain, 72x72",
            "Ringless Shower Curtain, 72x72, White",
            "Shower Curtain with No Hooks, 72x72",
            MUST_PASS_RINGLESS,
        ]:
            assert "no_hook_ringless" in _features_of(tax, title), title
            assert "with_hooks" not in _features_of(tax, title), title
        # 说 “无挂钩” 并不等于免挂钩设计
        assert "no_hook_ringless" not in _features_of(
            tax, "Shower Curtain, Hooks Not Included, 72x72"
        )
        assert "no_hook_ringless" not in _features_of(tax, "Shower Curtain, 72x72, White")

    # ---- material ----------------------------------------------------------------
    @pytest.mark.parametrize(
        ("title", "expected_material"),
        [
            ("Waffle Cotton Shower Curtain", "waffle"),
            ("100% Polyester Waffle Shower Curtain", "waffle"),
            ("Waffle Weave Microfiber Fabric Shower Curtain", "waffle"),
            ("100% Cotton Waffle Weave Shower Curtain", "waffle"),
            ("Waffle Shower Curtain, Cotton Fabric, 72x72", "waffle"),
            ("Polyester Fabric Shower Curtain, 72x72", "polyester_microfiber"),
            ("Microfiber Shower Curtain, 72x72", "polyester_microfiber"),
            ("Cotton Fabric Shower Curtain, 72x72", "cotton"),
            ("100% Cotton Shower Curtain, 72x72", "cotton"),
            ("Linen Textured Polyester Shower Curtain, 72x72", "linen_flax"),
            ("Linen Cotton Shower Curtain", "linen_flax"),
            ("Flax Linen Shower Curtain", "linen_flax"),
            ("Tufted Shower Curtain", "tufted_textured"),
            ("Chenille Shower Curtain", "chenille"),
            ("Bamboo Shower Curtain", "bamboo"),
            ("Satin Shower Curtain", "satin_silk"),
            ("Silk Shower Curtain", "satin_silk"),
            ("Sheer Lace Shower Curtain, 72x72", "sheer"),
            ("Mesh Fabric Shower Curtain, 72x72", "mesh"),
            ("PEVA Shower Curtain", "vinyl_peva"),
            ("Vinyl Shower Curtain", "vinyl_peva"),
            ("PVC Shower Curtain", "waterproof_plastic"),
            ("Waterproof Plastic Shower Curtain", "waterproof_plastic"),
            ("100% Waterproof TPU Shower Curtain, 72x72", "waterproof_plastic"),
            ("Velvet Shower Curtain", "other"),
            ("Generic Fabric Shower Curtain, 72x72", "other"),
            ("Cotton Candy Shower Curtain, 72x72", "unknown"),
            ("Shower Curtain, 72x72, White", "unknown"),
            ("Shower Curtain with Mesh Window, 72x72", "unknown"),
            ("Mesh Top Window Shower Curtain, 72x72", "unknown"),
        ],
    )
    def test_material_labels_and_priority(
        self, tax: Taxonomy, title: str, expected_material: str
    ) -> None:
        assert _labels(tax, title, "material") == [expected_material]

    def test_waffle_beats_polyester_cotton_and_generic_fabric(self, tax: Taxonomy) -> None:
        for title in [
            "Waffle Shower Curtain, 100% Polyester, 72x72",
            "100% Polyester Waffle Weave Shower Curtain",
            "Waffle Cotton Shower Curtain",
            "Fabric Waffle Shower Curtain",
        ]:
            assert _labels(tax, title, "material") == ["waffle"], title
            assert "polyester_microfiber" not in _labels(tax, title, "material")
            assert "cotton" not in _labels(tax, title, "material")
        # 对照：没有 waffle 时才落到泛化纤维
        assert _labels(tax, "Polyester Fabric Shower Curtain", "material") == [
            "polyester_microfiber"
        ]
        assert _labels(tax, "Cotton Fabric Shower Curtain", "material") == ["cotton"]
        assert _labels(tax, "Fabric Shower Curtain", "material") == ["other"]

    @pytest.mark.parametrize(
        ("title", "expected_material"),
        [
            ("Waterproof Shower Curtain", "unknown"),
            ("Water Resistant Shower Curtain, 72x72", "unknown"),
            ("Waterproof Fabric Shower Curtain, 72x72", "other"),
            ("Waterproof Plastic Shower Curtain", "waterproof_plastic"),
            ("Waterproof PEVA Shower Curtain", "vinyl_peva"),
            ("100% Waterproof TPU Shower Curtain, 72x72", "waterproof_plastic"),
        ],
    )
    def test_waterproof_is_feature_not_plastic_material(
        self, tax: Taxonomy, title: str, expected_material: str
    ) -> None:
        assert _labels(tax, title, "material") == [expected_material]
        assert "water_repellent" in _features_of(tax, title), title

    # ---- style -------------------------------------------------------------------
    @pytest.mark.parametrize(
        ("title", "style_label"),
        [
            ("White Shower Curtain, 72x72", "solid_neutral"),
            ("Grey Shower Curtain, 72x72", "solid_neutral"),
            ("Striped Shower Curtain, 72x72", "stripe_plaid_geo"),
            ("Floral Shower Curtain, 72x72", "floral_botanical"),
            ("Beach Shower Curtain, 72x72", "coastal_tropical"),
            ("Cartoon Dog Shower Curtain, 72x72", "cartoon_kids"),
            ("Boho Farmhouse Shower Curtain, 72x72", "boho_farmhouse"),
            ("Vintage Shower Curtain, 72x72", "vintage_retro"),
            ("Luxury Hotel Shower Curtain, 72x72", "luxury_modern"),
            ("Christmas Shower Curtain, 72x72", "holiday_seasonal"),
            ("Personalized Shower Curtain, 72x72", "personalized_custom"),
        ],
    )
    def test_style_label_coverage(self, tax: Taxonomy, title: str, style_label: str) -> None:
        assert style_label in _labels(tax, title, "style"), title

    @pytest.mark.parametrize(
        "title",
        [
            MUST_PASS_CUSTOM,
            "Custom Photo Shower Curtain",
            "Personalized Shower Curtain, 72x72",
            "Shower Curtain with Photo, 72x72",
            "Customizable Shower Curtain, 72x72",
        ],
    )
    def test_personalized_custom_always_present(self, tax: Taxonomy, title: str) -> None:
        assert "personalized_custom" in _labels(tax, title, "style"), title

    def test_personalized_custom_is_primary_over_other_styles(self, tax: Taxonomy) -> None:
        # 风格多选可同时带 holiday_seasonal，但 personalized_custom 必须排第一（primary）
        for title in [
            "Custom Christmas Shower Curtain, 72x72",
            "Personalized Photo Shower Curtain, Christmas Gift, 72x72",
            "Custom Floral Shower Curtain, 72x72",
        ]:
            flat = _flat(tax, title)
            assert "personalized_custom" in flat["style"], title
            assert flat["style"][0] == "personalized_custom", title
            assert tax.primary(title)["style"] == "personalized_custom", title
        assert _flat(tax, "Custom Christmas Shower Curtain, 72x72")["style"] == [
            "personalized_custom",
            "holiday_seasonal",
        ]

    def test_holiday_and_bundle_evidence(self, tax: Taxonomy) -> None:
        # 仅 “Christmas” 但没有多件套证据 → 仍是单幅
        assert _flat(tax, "Christmas Shower Curtain, 72x72")["form"] == ["single_curtain"]
        assert _flat(tax, "Christmas Shower Curtain Set, 72x72, White")["form"] == [
            "single_curtain"
        ]
        assert _flat(tax, "Christmas Shower Curtain Set, 72x72, White")["style"] == [
            "solid_neutral",
            "holiday_seasonal",
        ]
        # bath mat / toilet lid cover / rug 等多件套证据 → bathroom_bundle
        assert _flat(tax, "Christmas Shower Curtain with Toilet Lid Cover and Bath Mat")[
            "form"
        ] == ["bathroom_bundle"]
        # “Shower Curtain Set” 本身不是 multi-piece 证据
        assert _flat(tax, "4 Piece Shower Curtain Set with Non-Slip Rugs, Toilet Lid Cover and Bath Mat")[
            "form"
        ] == ["bathroom_bundle"]

    # ---- features ----------------------------------------------------------------
    @pytest.mark.parametrize(
        ("title", "feature"),
        [
            ("Shower Curtain with Hooks Included, 72x72", "with_hooks"),
            ("Shower Curtain, 12 Hooks, 72x72, White", "with_hooks"),
            ("No Hook Shower Curtain, 72x72, White", "no_hook_ringless"),
            ("Shower Curtain with Snap in Liner, 72x72", "snap_in_liner"),
            ("Shower Curtain with Mesh Window, 72x72", "mesh_top_window"),
            ("Shower Curtain with Bottom Magnets, 72x72", "weighted_hem_magnets"),
            ("Shower Curtain with Magnets, 72x72", "weighted_hem_magnets"),
            ("Shower Curtain, Water Repellent, 72x72", "water_repellent"),
            ("Quick-Dry Shower Curtain, 72x72", "quick_dry"),
            ("Machine Washable Shower Curtain, 72x72", "washable"),
            ("Shower Curtain with See Through Top Window, 72x72", "clear_window_see_through"),
            ("Shower Curtain with Clear Window, 72x72", "clear_window_see_through"),
            ("Shower Curtain with Pocket Organizer, 72x72", "pocket_organizer"),
            ("Shower Curtain with Pockets, 72x72", "pocket_organizer"),
            ("Anti-Mold Shower Curtain, 72x72", "anti_mold"),
        ],
    )
    def test_feature_label_coverage(self, tax: Taxonomy, title: str, feature: str) -> None:
        assert feature in _features_of(tax, title), title

    def test_pocket_organizer_not_fired_by_print_pockets(self, tax: Taxonomy) -> None:
        # “Cats in Pockets” 是印花描述，不是收纳口袋
        assert "pocket_organizer" not in _features_of(tax, "Cats in Pockets Shower Curtain, 72x72")
        assert "pocket_organizer" in _features_of(tax, "Shower Curtain with Pockets, 72x72")
        assert "pocket_organizer" in _features_of(
            tax, "Shower Curtain with Pocket Organizer, 72x72"
        )

    def test_magnets_feature_requires_weighted_or_magnetic_hem_evidence(self, tax: Taxonomy) -> None:
        # 泛泛的 “Magnetic Shower Curtain” 可能指磁性纱门，不据此判 weighted_hem_magnets
        assert "weighted_hem_magnets" not in _features_of(tax, "Magnetic Shower Curtain, 72x72")
        assert "weighted_hem_magnets" not in _features_of(
            tax, "Magnetic Folding Shower Curtain, 72x72"
        )
        assert "weighted_hem_magnets" in _features_of(
            tax, "Shower Curtain with Magnets, 72x72"
        )
        assert "weighted_hem_magnets" in _features_of(
            tax, "Shower Curtain with Bottom Magnets, 72x72"
        )
        assert "weighted_hem_magnets" in _features_of(
            tax, "Shower Curtain, Weighted Hem, 72x72"
        )

    # ---- size --------------------------------------------------------------------
    @pytest.mark.parametrize(
        ("title", "expected_size"),
        [
            ("Shower Curtain, 72x72, White", "standard_72x72"),
            ("Shower Curtain 72 x 72 Inches", "standard_72x72"),
            ('Shower Curtain 72"W x 72"L', "standard_72x72"),
            ("Shower Curtain 71'' x 74''", "standard_72x72"),
            ("Shower Curtain, 71x74, White", "standard_72x72"),
            ("Shower Curtain 72x76", "wide_72x75"),
            ('Shower Curtain 72"x75"', "wide_72x75"),
            ("Shower Curtain 72x77", "long_72x78"),
            ("Shower Curtain 72x78", "long_72x78"),
            ("Shower Curtain 72x80", "extra_long_72x84"),
            ("Shower Curtain 72x84", "extra_long_72x84"),
            ("Shower Curtain 72x90", "extra_long_72x84"),
            ("Shower Curtain 90x72", "extra_wide_108x72"),
            ("Shower Curtain 108x72", "extra_wide_108x72"),
            ("Shower Curtain 120x72", "extra_wide_108x72"),
            ("Shower Curtain 36x72", "stall_48x72"),
            ("Shower Curtain 36 x 72 Inch", "stall_48x72"),
            ("Shower Curtain 48x72", "stall_48x72"),
            ("Shower Curtain 44x63", "stall_48x72"),
            ("Shower Curtain, 60x72, White", "other"),
            ("Extra Long Shower Curtain", "unknown"),
            ("Shower Curtain, 72x72, White", "standard_72x72"),
        ],
    )
    def test_size_buckets(self, tax: Taxonomy, title: str, expected_size: str) -> None:
        assert _labels(tax, title, "size") == [expected_size]
        _assert_result_invariants(tax, title, tax.classify(title))

    def test_size_evidence_and_number_context(self, tax: Taxonomy) -> None:
        # 挂钩数量/窗口描述里的 72x72 等不抢尺寸；尺寸 evidence 就是尺寸子串
        assert _hit(tax, "Shower Curtain, 72x72, White", "size", "standard_72x72").evidence == (
            "72x72"
        )
        assert _labels(tax, "Shower Curtain with Sheer Top Window, 72x72", "size") == [
            "standard_72x72"
        ]
        assert _labels(tax, "Shower Curtain, 12 Hooks, 72x72, White", "size") == [
            "standard_72x72"
        ]
        assert _labels(tax, "Shower Curtain 72 x 84 Inch", "size") == ["extra_long_72x84"]

    # ---- 真实榜单标题（截取到分类所需部分）---------------------------------------
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            (
                "eachope No Hook Waffle Shower Curtain, No Liner Needed, 71x74 Inch, White",
                {
                    "form": ["single_curtain"],
                    "material": ["waffle"],
                    "style": ["solid_neutral"],
                    "features": ["no_hook_ringless"],
                    "size": ["standard_72x72"],
                },
            ),
            (
                "DOSLY IDÉES Farmhouse Shower Curtain, Beige and Gray Stripe, "
                "Linen and Cotton Woven Fabric",
                {
                    "form": ["single_curtain"],
                    "material": ["linen_flax"],
                    "style": ["solid_neutral", "stripe_plaid_geo", "boho_farmhouse"],
                    "features": [],
                    "size": ["unknown"],
                },
            ),
            (
                "Seasonwood Linen Shower Curtain Farmhouse Bathroom Decor 72x72 Inches",
                {
                    "form": ["single_curtain"],
                    "material": ["linen_flax"],
                    "style": ["boho_farmhouse"],
                    "features": [],
                    "size": ["standard_72x72"],
                },
            ),
            (
                "BigFoot Clear Shower Curtain - 72x72 Odorless Plastic with Magnets, "
                "Washable Long Bathroom Curtain - Premium PEVA Waterproof",
                {
                    "form": ["single_curtain"],
                    "material": ["vinyl_peva"],
                    "style": ["luxury_modern"],
                    "features": ["weighted_hem_magnets", "water_repellent", "washable"],
                    "size": ["standard_72x72"],
                },
            ),
            (
                "Custom Shower Curtain Personalized Photo Text Design 44x63 inch",
                {
                    "form": ["single_curtain"],
                    "material": ["unknown"],
                    "style": ["personalized_custom"],
                    "features": [],
                    "size": ["stall_48x72"],
                },
            ),
            (
                "ORTIGIA Linen Textured Ruffle Shower Curtain, Cream, 72 x 84 Inch",
                {
                    "form": ["single_curtain"],
                    "material": ["linen_flax"],
                    "style": ["solid_neutral", "vintage_retro"],
                    "features": [],
                    "size": ["extra_long_72x84"],
                },
            ),
            (
                "Moon Phase Shower Curtain Set Floral Gothic Witchy Butterfly Bathroom Decor, 60Wx71H",
                {
                    "form": ["single_curtain"],
                    "material": ["unknown"],
                    "style": ["floral_botanical", "vintage_retro"],
                    "features": [],
                    "size": ["other"],
                },
            ),
            (
                "Powerful Anti-Billowing Magnetic Shower Curtain Weights for Splash-Free Bath Experience",
                {
                    "form": ["curtain_hooks_accessories"],
                    "material": ["unknown"],
                    "style": [],
                    "features": ["weighted_hem_magnets"],
                    "size": ["unknown"],
                },
            ),
            (
                "AmazerBath Shower Curtain, Washable Cloth Black Shower Curtain Sets with "
                "12 Shower Curtain Hooks",
                {
                    "form": ["single_curtain"],
                    "material": ["other"],
                    "style": ["solid_neutral"],
                    "features": ["washable", "with_hooks"],
                    "size": ["unknown"],
                },
            ),
            (
                "River Dream No Hook Shower Curtain with Snap-in Liner Set, White, 71x74",
                {
                    "form": ["curtain_liner_set"],
                    "material": ["unknown"],
                    "style": ["solid_neutral"],
                    "features": ["no_hook_ringless", "snap_in_liner"],
                    "size": ["standard_72x72"],
                },
            ),
        ],
    )
    def test_real_ranking_title_examples(
        self, tax: Taxonomy, title: str, expected: dict[str, list[str]]
    ) -> None:
        assert _flat(tax, title) == expected
        _assert_result_invariants(tax, title, tax.classify(title))

    def test_adversarial_long_titles_do_not_catastrophically_backtrack(
        self, tax: Taxonomy
    ) -> None:
        # 长标题 + 大量重复诱导词（with / No Hook / Waterproof）必须在远小于 1s 内完成
        title = (
            "Shower Curtain with " * 60
            + "White "
            + "No Hook " * 60
            + "72x72 "
            + "Waterproof Washable " * 40
            + "A" * 2000
        )
        start = time.perf_counter()
        result = tax.classify(title)
        elapsed = time.perf_counter() - start
        assert elapsed < 2.0, f"classify took {elapsed:.3f}s"
        assert [h.label for h in result["form"]] == ["single_curtain"]
        assert [h.label for h in result["material"]] == ["unknown"]
        assert [h.label for h in result["size"]] == ["standard_72x72"]
        assert "no_hook_ringless" in {h.label for h in result["features"]}
        assert "water_repellent" in {h.label for h in result["features"]}
        assert "washable" in {h.label for h in result["features"]}

        title2 = "Shower Curtain Hooks " * 200 + "12 Pcs " + "with " * 300
        start = time.perf_counter()
        result2 = tax.classify(title2)
        elapsed2 = time.perf_counter() - start
        assert elapsed2 < 2.0, f"classify took {elapsed2:.3f}s"
        assert [h.label for h in result2["form"]] == ["curtain_hooks_accessories"]
        assert "with_hooks" not in {h.label for h in result2["features"]}

    def test_documented_v1_limitations(self, tax: Taxonomy) -> None:
        """记录 v1 有意接受的关键词启发式取舍（不是回归 bug，若改规则请同步更新）。"""
        # 1) 标题里 “Sheer Top Window” 的 Sheer 同时也被当成材质 sheer；
        #    “Mesh Window” 则不会被当成 mesh 材质（只有 Fabric/Material 上下文才判 mesh）。
        assert _flat(tax, "Shower Curtain with Sheer Top Window, 72x72")["material"] == ["sheer"]
        assert _flat(tax, "Shower Curtain with Mesh Window, 72x72")["material"] == ["unknown"]
        # 2) Lace 是女装复古元素 → 同时归入 vintage_retro
        assert "vintage_retro" in _labels(tax, "Sheer Lace Shower Curtain, 72x72", "style")
        # 3) 非英寸/NxN 的尺寸写法不猜换算，归 size other
        assert _flat(tax, "180x180cm Shower Curtain")["size"] == ["other"]
        # 4) “Magnetic” 单独出现不判 weighted_hem_magnets；必须有磁吸下摆/磁铁/配重证据
        assert "weighted_hem_magnets" not in _features_of(tax, "Magnetic Shower Curtain, 72x72")
        # 5) “Cotton Candy” 不算 cotton 材质（单词边界 + 否定短语）
        assert _flat(tax, "Cotton Candy Shower Curtain, 72x72")["material"] == ["unknown"]


# =====================================================================================
# 5. 配置校验（schema / 正则错误 → TaxonomyConfigError）
# =====================================================================================
MINIMAL_YAML = (
    "version: '9.9'\n"
    "dimensions:\n"
    "  - key: form\n"
    "    name: 形态\n"
    "    multi: false\n"
    "    labels:\n"
    "      - key: a\n"
    "        name: 标签A\n"
    "        patterns:\n"
    "          - \\ba\\b\n"
    "      - key: unknown\n"
    "        name: 未知\n"
    "        patterns: []\n"
)

BAD_SCHEMAS = {
    "version 缺失": MINIMAL_YAML.replace("version: '9.9'\n", ""),
    "version 非法": MINIMAL_YAML.replace("version: '9.9'", "version: 'v1'"),
    "dimensions 为空": "version: '1.0'\ndimensions: []\n",
    "dimensions 缺失": "version: '1.0'\n",
    "multi 非布尔": MINIMAL_YAML.replace("multi: false", "multi: 'no'"),
    "多选维度出现 unknown": MINIMAL_YAML.replace("multi: false", "multi: true"),
    "单选维度缺少 unknown": MINIMAL_YAML.replace(
        "      - key: unknown\n        name: 未知\n        patterns: []\n", ""
    ),
    "unknown 不在最后": (
        "version: '1.0'\n"
        "dimensions:\n"
        "  - key: form\n"
        "    name: 形态\n"
        "    multi: false\n"
        "    labels:\n"
        "      - key: unknown\n"
        "        name: 未知\n"
        "        patterns: []\n"
        "      - key: a\n"
        "        name: 标签A\n"
        "        patterns:\n"
        "          - \\ba\\b\n"
    ),
    "unknown 带 patterns": MINIMAL_YAML.replace(
        "      - key: unknown\n        name: 未知\n        patterns: []\n",
        "      - key: unknown\n        name: 未知\n        patterns:\n          - never\n",
    ),
    "普通标签无 patterns": MINIMAL_YAML.replace(
        "        patterns:\n          - \\ba\\b\n", "        patterns: []\n"
    ),
    "pattern 非字符串": MINIMAL_YAML.replace("          - \\ba\\b\n", "          - 123\n"),
    "标签 key 非法": MINIMAL_YAML.replace("      - key: a\n", "      - key: A\n", 1),
    "标签 key 重复": MINIMAL_YAML.replace(
        "      - key: unknown\n        name: 未知\n        patterns: []\n",
        "      - key: a\n        name: 重复标签\n        patterns:\n          - \\bz\\b\n"
        "      - key: unknown\n        name: 未知\n        patterns: []\n",
    ),
}


class TestConfigValidation:
    def test_from_text_minimal_config_works(self) -> None:
        small = Taxonomy.from_text(MINIMAL_YAML)
        assert small.version == "9.9"
        assert small.source == "<memory>"
        assert [d.key for d in small.dimensions()] == ["form"]
        assert small.classify_flat("A thing") == {"form": ["a"]}
        assert small.classify_flat("zzz") == {"form": ["unknown"]}
        assert small.classify_flat(None) == {"form": ["unknown"]}
        assert small.classify_flat("") == {"form": ["unknown"]}
        assert small.classify("A thing")["form"][0].evidence == "A"

    def test_from_file_custom_path_and_source(self, tmp_path: Path) -> None:
        custom = tmp_path / "my-taxonomy.yaml"
        custom.write_text(MINIMAL_YAML, encoding="utf-8")
        loaded = Taxonomy.from_file(custom)
        assert loaded.version == "9.9"
        assert loaded.source == str(custom)
        assert Taxonomy.from_file(str(custom)).version == "9.9"
        assert load_taxonomy(custom).version == "9.9"
        assert load_taxonomy().version == "1.0.0"

    def test_missing_file_raises_config_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist.yaml"
        with pytest.raises(TaxonomyConfigError) as excinfo:
            Taxonomy.from_file(missing)
        assert "无法读取" in str(excinfo.value)

    @pytest.mark.parametrize(
        "text",
        [
            "version: '1.0'\ndimensions: [unclosed\n",
            "- just\n- a list\n",
            "",
            "hello",
        ],
    )
    def test_malformed_yaml_or_non_mapping_raises(self, text: str) -> None:
        with pytest.raises(TaxonomyConfigError):
            Taxonomy.from_text(text)

    @pytest.mark.parametrize("case_name", list(BAD_SCHEMAS))
    def test_invalid_schema_raises_config_error(self, case_name: str) -> None:
        with pytest.raises(TaxonomyConfigError):
            Taxonomy.from_text(BAD_SCHEMAS[case_name])

    def test_invalid_regex_raises_config_error(self) -> None:
        bad_regex = MINIMAL_YAML.replace("\\ba\\b", "(unclosed")
        assert bad_regex != MINIMAL_YAML
        with pytest.raises(TaxonomyConfigError) as excinfo:
            Taxonomy.from_text(bad_regex)
        assert "正则" in str(excinfo.value)
