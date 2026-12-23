"""v0.3.0 配置兼容：data/config 用户覆盖、settings 深合并、taxonomy 覆盖与路径语义。

覆盖点：
* ``resolve_paths``：user_config_dir = <data_dir>/config；taxonomy 覆盖存在时优先；
* ``load_settings``：根 settings.yaml + <data_dir>/config/settings.yaml 深合并，
  只写想改的键即可，未覆盖的嵌套字段保留根默认值；空覆盖/无覆盖不报错；
* ``deep_merge``：递归规则、list/标量/None 整体替换、不修改入参；
* 环境变量（RANKWATCH_HOME / RANKWATCH_DATA_DIR / RANKWATCH_DB）优先级不变；
* ``AppPaths`` 向后兼容：旧式 9 字段构造仍可用，user_config_dir 自动补齐。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from rankwatch import config as config_module  # noqa: E402
from rankwatch.config import (  # noqa: E402
    AppPaths,
    deep_merge,
    load_settings,
    resolve_paths,
)

_ENV_NAMES = ("RANKWATCH_HOME", "RANKWATCH_DATA_DIR", "RANKWATCH_DB")


@pytest.fixture(autouse=True)
def _clean_rankwatch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离外部环境变量，保证“默认路径”断言稳定。"""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _make_root(tmp_path: Path, name: str = "root") -> Path:
    """复制项目真实 config/ 到临时根目录，得到可自由写覆盖的真实默认配置。"""
    root = tmp_path / name
    shutil.copytree(PROJECT_ROOT / "config", root / "config")
    return root


def _write_override(data_dir: Path, text: str) -> Path:
    target = data_dir / "config" / "settings.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


# ---------------------------------------------------------------- resolve_paths
class TestResolvePaths:
    def test_defaults_user_config_and_taxonomy_from_root(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        paths = resolve_paths(root=root)

        assert paths.root == root.resolve()
        assert paths.data_dir == (root / "data").resolve()
        assert paths.db_path == (root / "data" / "rankwatch.db").resolve()
        assert paths.user_config_dir == (root / "data" / "config").resolve()
        # 没有 data/config/taxonomy.yaml 时沿用项目根 config/taxonomy.yaml
        assert paths.taxonomy_file == (root / "config" / "taxonomy.yaml").resolve()
        assert paths.config_dir == (root / "config").resolve()

    def test_taxonomy_override_in_data_config_takes_precedence(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        override = root / "data" / "config" / "taxonomy.yaml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text("version: '9.9.9'\n", encoding="utf-8")

        paths = resolve_paths(root=root)

        assert paths.taxonomy_file == override.resolve()
        assert paths.user_config_dir == override.parent.resolve()
        # 根配置仍在原处、未被改写
        assert (root / "config" / "taxonomy.yaml").is_file()
        assert paths.config_dir == (root / "config").resolve()

    def test_existing_override_dir_without_taxonomy_falls_back_to_root(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        _write_override(root / "data", "weekly:\n  lookback_days: 14\n")

        paths = resolve_paths(root=root)

        assert paths.user_config_dir == (root / "data" / "config").resolve()
        assert paths.taxonomy_file == (root / "config" / "taxonomy.yaml").resolve()

    def test_env_paths_and_explicit_arguments_win(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "env-home"
        env_data = tmp_path / "env-data"
        env_db = tmp_path / "env-custom.db"
        monkeypatch.setenv("RANKWATCH_HOME", str(home))
        monkeypatch.setenv("RANKWATCH_DATA_DIR", str(env_data))
        monkeypatch.setenv("RANKWATCH_DB", str(env_db))

        paths = resolve_paths()
        assert paths.root == home.resolve()
        assert paths.data_dir == env_data.resolve()
        assert paths.user_config_dir == (env_data / "config").resolve()
        assert paths.db_path == env_db.resolve()
        assert paths.taxonomy_file == (home / "config" / "taxonomy.yaml").resolve()

        # 显式参数优先于环境变量
        explicit_root = tmp_path / "explicit-root"
        explicit_data = tmp_path / "explicit-data"
        explicit_db = tmp_path / "explicit.db"
        paths2 = resolve_paths(root=explicit_root, data_dir=explicit_data, db_path=explicit_db)
        assert paths2.root == explicit_root.resolve()
        assert paths2.data_dir == explicit_data.resolve()
        assert paths2.db_path == explicit_db.resolve()
        assert paths2.user_config_dir == (explicit_data / "config").resolve()

    def test_env_home_without_data_dir_uses_home_data(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = tmp_path / "env-home"
        monkeypatch.setenv("RANKWATCH_HOME", str(home))

        paths = resolve_paths()

        assert paths.data_dir == (home / "data").resolve()
        assert paths.db_path == (home / "data" / "rankwatch.db").resolve()

    def test_env_vars_empty_string_fall_back_to_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RANKWATCH_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("RANKWATCH_DATA_DIR", "")
        monkeypatch.setenv("RANKWATCH_DB", "")

        paths = resolve_paths()

        assert paths.data_dir == (tmp_path / "home" / "data").resolve()
        assert paths.db_path == (tmp_path / "home" / "data" / "rankwatch.db").resolve()


class TestAppPathsCompatibility:
    def test_nine_positional_fields_still_construct(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        data = tmp_path / "data"
        paths = AppPaths(
            root,
            root / "config",
            data,
            data / "rankwatch.db",
            data / "raw",
            data / "backups",
            data / "logs",
            data / "exports",
            root / "config" / "taxonomy.yaml",
        )
        assert paths.user_config_dir == (data / "config")
        assert paths.taxonomy_file == root / "config" / "taxonomy.yaml"

    def test_explicit_user_config_dir_is_kept(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        data = tmp_path / "data"
        custom = tmp_path / "custom-config"
        paths = AppPaths(
            root=root,
            config_dir=root / "config",
            data_dir=data,
            db_path=data / "rankwatch.db",
            raw_dir=data / "raw",
            backups_dir=data / "backups",
            logs_dir=data / "logs",
            exports_dir=data / "exports",
            taxonomy_file=root / "config" / "taxonomy.yaml",
            user_config_dir=custom,
        )
        assert paths.user_config_dir == custom


# ------------------------------------------------------------------ deep_merge
class TestDeepMerge:
    def test_nested_mapping_is_merged_recursively(self) -> None:
        base = {"a": {"b": 1, "c": {"d": 2, "e": 3}}, "top": "x"}
        override = {"a": {"c": {"d": 20, "f": 4}}, "new": True}

        merged = deep_merge(base, override)

        assert merged == {
            "a": {"b": 1, "c": {"d": 20, "e": 3, "f": 4}},
            "top": "x",
            "new": True,
        }

    def test_non_mapping_values_replace_whole_value(self) -> None:
        base = {"list": [1, 2, 3], "scalar": "old", "none": "keep", "dict": {"a": 1}}
        override = {"list": [9], "scalar": 42, "none": None, "dict": "not-a-mapping"}

        merged = deep_merge(base, override)

        assert merged["list"] == [9]
        assert merged["scalar"] == 42
        assert merged["none"] is None
        assert merged["dict"] == "not-a-mapping"

    def test_override_can_replace_scalar_with_mapping(self) -> None:
        assert deep_merge({"x": 1}, {"x": {"nested": True}}) == {"x": {"nested": True}}

    def test_inputs_are_not_mutated(self) -> None:
        base = {"a": {"b": 1}}
        override = {"a": {"c": 2}}
        deep_merge(base, override)
        assert base == {"a": {"b": 1}}
        assert override == {"a": {"c": 2}}

    def test_empty_override_returns_equal_copy(self) -> None:
        base = {"a": {"b": 1}}
        merged = deep_merge(base, {})
        assert merged == base
        merged["a"]["b"] = 99
        # 顶层与嵌套 dict 都是新对象，不与 base 共享可变结构
        assert base == {"a": {"b": 1}}


# --------------------------------------------------------------- load_settings
class TestLoadSettingsOverrides:
    def test_defaults_without_override(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)

        settings = load_settings(root=root)

        assert settings.marketplace == "US"
        assert settings.report_tz == "Asia/Shanghai"
        assert settings.refresh.concurrency == 1
        assert settings.refresh.board_retries == 2
        assert settings.refresh.retry_backoff_base_ms == 800
        assert settings.refresh.http_timeout_s == 30.0
        assert settings.refresh.stop_on_captcha is True
        assert settings.weekly.lookback_days == 28
        assert settings.weekly.history_min_days == 21
        assert settings.weekly.prev_week_min_days == 4
        assert settings.retention.product_raw_days == 14
        assert settings.retention.backup_keep == 7
        assert settings.default_board in {b.id for b in settings.boards}

    def test_partial_override_deep_merges_with_root_defaults(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        data = root / "data"
        _write_override(
            data,
            "refresh:\n"
            "  retry_backoff_base_ms: 111\n"
            "weekly:\n"
            "  lookback_days: 14\n"
            "retention:\n"
            "  backup_keep: 3\n",
        )

        settings = load_settings(root=root)

        # 覆盖的键生效
        assert settings.refresh.retry_backoff_base_ms == 111
        assert settings.weekly.lookback_days == 14
        assert settings.retention.backup_keep == 3
        # 同一 section 未覆盖的键仍来自根配置
        assert settings.refresh.concurrency == 1
        assert settings.refresh.board_retries == 2
        assert settings.refresh.product_retries == 2
        assert settings.refresh.retry_backoff_max_ms == 5000
        assert settings.refresh.http_timeout_s == 30.0
        assert settings.refresh.stop_on_captcha is True
        assert settings.weekly.history_min_days == 21
        assert settings.weekly.prev_week_min_days == 4
        assert settings.retention.product_raw_days == 14
        assert settings.retention.keep_failed_raw is True
        # 未覆盖的顶层字段与榜单不变
        assert settings.marketplace == "US"
        assert settings.report_tz == "Asia/Shanghai"
        assert settings.boards == load_settings(root=_make_root(tmp_path, "root2")).boards

    def test_override_can_change_top_level_scalars_and_booleans(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        _write_override(
            root / "data",
            "marketplace: DE\n"
            "report_tz: Europe/Berlin\n"
            "refresh:\n"
            "  stop_on_captcha: false\n"
            "  http_timeout_s: 12.5\n",
        )

        settings = load_settings(root=root)

        assert settings.marketplace == "DE"
        assert settings.report_tz == "Europe/Berlin"
        assert settings.refresh.stop_on_captcha is False
        assert settings.refresh.http_timeout_s == 12.5
        assert settings.refresh.concurrency == 1

    def test_empty_or_comment_only_override_is_ignored(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        _write_override(root / "data", "# 用户暂时不覆盖任何值\n")

        settings = load_settings(root=root)

        assert settings.weekly.lookback_days == 28
        assert settings.refresh.retry_backoff_base_ms == 800

    def test_invalid_override_yaml_raises_value_error(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        _write_override(root / "data", "- 这不是 mapping\n- 而是 list\n")

        with pytest.raises(ValueError, match="顶层必须是 mapping"):
            load_settings(root=root)

    def test_missing_root_settings_still_raises_file_not_found(self, tmp_path: Path) -> None:
        root = tmp_path / "no-config-root"
        root.mkdir()

        with pytest.raises(FileNotFoundError, match="settings.yaml"):
            load_settings(root=root)

    def test_explicit_data_dir_selects_override_location(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        data = tmp_path / "separate-data"
        _write_override(data, "weekly:\n  lookback_days: 9\n")

        settings = load_settings(root=root, data_dir=data)

        assert settings.weekly.lookback_days == 9
        assert settings.weekly.history_min_days == 21

    def test_rankwatch_data_dir_env_is_honored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _make_root(tmp_path)
        env_data = tmp_path / "env-data"
        _write_override(env_data, "retention:\n  backup_keep: 2\n")
        monkeypatch.setenv("RANKWATCH_DATA_DIR", str(env_data))

        settings = load_settings(root=root)

        assert settings.retention.backup_keep == 2
        assert settings.retention.product_raw_days == 14

    def test_explicit_data_dir_argument_beats_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _make_root(tmp_path)
        env_data = tmp_path / "env-data"
        explicit_data = tmp_path / "explicit-data"
        _write_override(env_data, "weekly:\n  lookback_days: 5\n")
        _write_override(explicit_data, "weekly:\n  lookback_days: 13\n")
        monkeypatch.setenv("RANKWATCH_DATA_DIR", str(env_data))

        assert load_settings(root=root).weekly.lookback_days == 5
        assert load_settings(root=root, data_dir=explicit_data).weekly.lookback_days == 13

    def test_root_none_honors_rankwatch_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = _make_root(tmp_path, "home")
        _write_override(home / "data", "marketplace: CA\n")
        monkeypatch.setenv("RANKWATCH_HOME", str(home))

        settings = load_settings()

        assert settings.marketplace == "CA"
        assert settings.weekly.lookback_days == 28

    def test_root_none_without_env_uses_project_root_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 用临时根替换 PROJECT_ROOT，验证默认布局 <project>/data/config/settings.yaml 的覆盖被读到。
        fake_project = _make_root(tmp_path, "fake-project")
        _write_override(fake_project / "data", "weekly:\n  lookback_days: 10\n")
        monkeypatch.setattr(config_module, "PROJECT_ROOT", fake_project)

        assert load_settings().weekly.lookback_days == 10
        assert resolve_paths().user_config_dir == (fake_project / "data" / "config").resolve()

    def test_cli_style_paths_and_settings_share_data_dir(self, tmp_path: Path) -> None:
        root = _make_root(tmp_path)
        data = tmp_path / "custom-data"
        _write_override(data, "refresh:\n  concurrency: 3\n")
        (data / "config" / "taxonomy.yaml").write_text("version: '9.9.9'\n", encoding="utf-8")

        paths = resolve_paths(root=root, data_dir=data)
        settings = load_settings(paths.root, data_dir=paths.data_dir)

        assert settings.refresh.concurrency == 3
        assert paths.taxonomy_file == (data / "config" / "taxonomy.yaml").resolve()
