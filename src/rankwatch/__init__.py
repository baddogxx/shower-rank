"""Shower Rank — 本地亚马逊浴帘榜单监测与周度新品分析。"""

from pathlib import Path


def _read_version() -> str:
    """The project-level VERSION file is the single source of truth."""
    for candidate in (Path(__file__).resolve().parents[2] / "VERSION",):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return "0.0.0"


__version__ = _read_version()
