"""Render the v0.3.0 architecture overview diagram to docs/assets/architecture-overview.png.

Usage (from the repository root):
    .venv\\Scripts\\python.exe scripts\\render_architecture.py

The diagram is intentionally maintained as a picture for README/docs readers.  The
text-level architecture (with Mermaid diagrams) lives in docs/ARCHITECTURE.md.
Requires Pillow and the Microsoft YaHei fonts that ship with Windows.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "assets" / "architecture-overview.png"
FONT_DIR = Path(r"C:\Windows\Fonts")

S = 2  # supersampling factor; logical canvas is 1800 x 1200
W, H = 1800, 1200

BG = "#F3F6FA"
INK = "#0F172A"
MUTED = "#475569"
LINE = "#D7E0EA"
BLUE = "#2563EB"
BLUE_BG = "#EAF2FF"
TEAL = "#0F766E"
TEAL_BG = "#E7F5F1"
AMBER = "#B45309"
AMBER_BG = "#FFF6E5"
PURPLE = "#6D28D9"
PURPLE_BG = "#F1ECFF"
DARK = "#132238"

img = Image.new("RGB", (W * S, H * S), BG)
d = ImageDraw.Draw(img)


@lru_cache(maxsize=None)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "msyhbd.ttc" if bold else "msyh.ttc"
    return ImageFont.truetype(str(FONT_DIR / name), size * S)


def P(*values: float) -> list[float]:
    return [v * S for v in values]


def box(x: float, y: float, w: float, h: float, *, fill: str, outline: str, radius: float = 16, width: float = 2, shadow: bool = False) -> None:
    if shadow:
        d.rounded_rectangle(P(x + 3, y + 5, x + w + 3, y + h + 5), radius=radius * S, fill="#E1E8F0")
    d.rounded_rectangle(P(x, y, x + w, y + h), radius=radius * S, fill=fill, outline=outline, width=int(width * S))


def text(x: float, y: float, value: str, *, size: int = 20, bold: bool = False, fill: str = INK, anchor: str = "la") -> None:
    d.text(P(x, y), value, font=font(size, bold), fill=fill, anchor=anchor)


def fit_text(x: float, y: float, value: str, *, max_w: float, size: int, bold: bool = False, fill: str = MUTED) -> float:
    """Draw a single line, shrinking it slightly if it would overflow max_w (logical px)."""
    actual = size
    while actual > 11 and d.textlength(value, font=font(actual, bold)) > max_w * S:
        actual -= 1
    if actual != size:
        print(f"[fit] {actual}px (was {size}): {value}")
    text(x, y, value, size=actual, bold=bold, fill=fill)
    return y + actual + 7


def card(x: float, y: float, w: float, h: float, title: str, lines: list[str], *, accent: str = BLUE, title_size: int = 23, body_size: int = 17, fill: str = "#FFFFFF", title_fill: str = INK) -> None:
    box(x, y, w, h, fill=fill, outline=LINE, shadow=True)
    d.rounded_rectangle(P(x, y + 18, x + 6, y + h - 18), radius=3 * S, fill=accent)
    text(x + 22, y + 12, title, size=title_size, bold=True, fill=title_fill)
    cy = y + 12 + title_size + 9
    for line in lines:
        cy = fit_text(x + 22, cy, line, max_w=w - 42, size=body_size, fill=MUTED)


def external(x: float, y: float, w: float, h: float, title: str, lines: list[str]) -> None:
    box(x, y, w, h, fill=DARK, outline=DARK, shadow=True)
    text(x + 22, y + 12, title, size=24, bold=True, fill="#FFFFFF")
    cy = y + 12 + 24 + 9
    for line in lines:
        cy = fit_text(x + 22, cy, line, max_w=w - 40, size=16, fill="#C9D6E8")


def dashed_segment(p1: tuple[float, float], p2: tuple[float, float], *, fill: str, width: float, dash: float = 12, gap: float = 7) -> None:
    x1, y1 = p1
    x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    length = (dx * dx + dy * dy) ** 0.5
    if length <= 0:
        return
    ux, uy = dx / length, dy / length
    pos = 0.0
    while pos < length:
        end = min(pos + dash, length)
        d.line(P(x1 + ux * pos, y1 + uy * pos, x1 + ux * end, y1 + uy * end), fill=fill, width=int(width * S))
        pos = end + gap


def arrowhead(tip: tuple[float, float], prev: tuple[float, float], *, fill: str, head: float = 12) -> None:
    x, y = tip
    px, py = prev
    dx, dy = x - px, y - py
    length = (dx * dx + dy * dy) ** 0.5 or 1
    ux, uy = dx / length, dy / length
    nx, ny = -uy, ux
    bx, by = x - ux * head, y - uy * head
    d.polygon(P(x, y, bx + nx * head * 0.48, by + ny * head * 0.48, bx - nx * head * 0.48, by - ny * head * 0.48), fill=fill)


def arrow(points: list[tuple[float, float]], *, color: str = BLUE, width: float = 3.5, dashed: bool = False, both: bool = False, head: float = 11) -> None:
    pts = [(float(x), float(y)) for x, y in points]
    # Leave room for the arrowhead(s) so the stroke does not poke through the tip.
    draw_pts = pts[:]
    if not both:
        draw_pts[-1] = (
            pts[-1][0] - (pts[-1][0] - pts[-2][0]) * (head * 0.85) / max(((pts[-1][0] - pts[-2][0]) ** 2 + (pts[-1][1] - pts[-2][1]) ** 2) ** 0.5, 1),
            pts[-1][1] - (pts[-1][1] - pts[-2][1]) * (head * 0.85) / max(((pts[-1][0] - pts[-2][0]) ** 2 + (pts[-1][1] - pts[-2][1]) ** 2) ** 0.5, 1),
        )
    else:
        p0, p1 = pts[0], pts[1]
        l0 = max(((p0[0] - p1[0]) ** 2 + (p0[1] - p1[1]) ** 2) ** 0.5, 1)
        draw_pts[0] = (p0[0] - (p1[0] - p0[0]) * (head * 0.85) / l0, p0[1] - (p1[1] - p0[1]) * (head * 0.85) / l0)

    if dashed:
        for a, b in zip(draw_pts, draw_pts[1:]):
            dashed_segment(a, b, fill=color, width=width)
    else:
        d.line([(x * S, y * S) for x, y in draw_pts], fill=color, width=int(width * S), joint="curve")
    arrowhead(pts[-1], pts[-2], fill=color, head=head)
    if both:
        arrowhead(pts[0], pts[1], fill=color, head=head)


def pill(cx: float, cy: float, value: str, *, fg: str, bg: str = BG, outline: str | None = None, size: int = 16, bold: bool = True) -> None:
    f = font(size, bold)
    tw = d.textlength(value, font=f) / S
    pad_x, height = 11, size + 12
    x1, y1 = cx - tw / 2 - pad_x, cy - height / 2
    d.rounded_rectangle(P(x1, y1, x1 + tw + 2 * pad_x, y1 + height), radius=height / 2 * S, fill=bg, outline=outline or bg, width=int(1.5 * S))
    d.text(P(cx, cy), value, font=f, fill=fg, anchor="mm")


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
d.rounded_rectangle(P(56, 32, 356, 66), radius=17 * S, fill=TEAL)
text(72, 39, "ARCHITECTURE  ·  v0.3.0", size=17, bold=True, fill="#FFFFFF")
text(56, 80, "Shower Rank 系统架构总览", size=46, bold=True)
text(58, 146, "本地优先  ·  手动刷新  ·  严格发布闸门  ·  面向他人的分发与签名在线更新", size=23, fill=MUTED)
text(1744, 46, "docs / ARCHITECTURE.md", size=16, fill="#64748B", anchor="ra")
text(1744, 76, "2026-12-23", size=16, fill="#64748B", anchor="ra")
d.line(P(56, 190, 1744, 190), fill="#D7E0EA", width=int(2 * S))

# ---------------------------------------------------------------------------
# External actors / systems
# ---------------------------------------------------------------------------
external(50, 204, 300, 114, "用户 / 浏览器", ["Chrome / Edge → 127.0.0.1:8501", "点击「开始刷新」「继续本轮」"])
external(470, 204, 410, 114, "Amazon 美国站", ["4 个榜单 Top100（热销 / 新品）", "商品详情页：竞品池 + 候选画像"])
external(1000, 204, 300, 114, "发布者 / 维护者", ["更新 VERSION / 发布说明", "执行构建、签名、上传"])
external(1400, 204, 350, 114, "HTTPS 静态更新源", ["update/stable/", "manifest.json + .sig + zip"])

# ---------------------------------------------------------------------------
# Boundaries
# ---------------------------------------------------------------------------
# installation boundary
box(50, 352, 1120, 728, fill="#F8FAFC", outline="#94A3B8", radius=22, width=2.5)
text(76, 364, "使用者电脑 · 安装目录", size=24, bold=True, fill="#334155")
text(1138, 370, "全量数据留在本机，升级永不删除 data/", size=16, fill="#64748B", anchor="ra")

# release boundary
box(1200, 352, 550, 728, fill="#FFFBEB", outline="#F0B45A", radius=22, width=2.5)
text(1222, 364, "发布侧 · 构建与分发", size=24, bold=True, fill="#7C4A03")

# ---------------------------------------------------------------------------
# Install: column 1 — bootstrap / launcher / updater / runtime
# ---------------------------------------------------------------------------
card(76, 412, 302, 132, "启动与更新托管 · launcher", [
    "start.bat → bootstrap/launcher.py",
    "单实例锁 · 健康检查 · 进程守护",
    "应用 pending；启动失败自动回滚",
], accent=TEAL, title_size=21)
card(76, 560, 302, 158, "更新器 · bootstrap/updater.py", [
    "拉取 manifest → Ed25519 验签",
    "SHA256 校验 → 暂存 → 事务安装",
    "updater_cli：check / stage / apply",
    "status / rollback",
], accent=AMBER, title_size=21)
card(76, 734, 302, 98, "运行状态 · .update/", [
    "installed / state / pending",
    "rollback/previous/ · launcher.log",
], accent=AMBER, title_size=21, body_size=16)
card(76, 848, 302, 110, "运行环境", [
    "完整包 .runtime：便携 Python 3.12",
    "lite / 源码：自动建 .venv（3.11+）",
], accent=TEAL, title_size=21, body_size=16)

# ---------------------------------------------------------------------------
# Install: column 2 — UI / query / refresh worker / sources
# ---------------------------------------------------------------------------
card(404, 412, 344, 172, "Streamlit 看板（app.py）", [
    "7 个页面：首页 / 周度 / 明细 / 候选 /",
    "竞品池 / 类型分析 / 数据设置",
    "周度筛选 · 5 维分类 · CSV 导出",
    "update_ui.py：软件更新面板",
], accent=BLUE, title_size=22, body_size=16.5)
card(404, 600, 344, 132, "查询与领域层", [
    "queries.py：页面只读视图",
    "weekly.py：周度新品纯计算",
    "taxonomy.py · maintenance.py",
], accent=BLUE, title_size=22, body_size=16.5)
card(404, 746, 344, 132, "刷新任务 · 独立子进程", [
    "worker.py → cli.py refresh --run-id N",
    "refresh.py · gate.py · parsers/*",
    "4 榜单 → 竞品池（硬）→ 候选（软）",
], accent=BLUE, title_size=22, body_size=16.5)
card(404, 892, 344, 74, "sources.py · HttpFetcher", [
    "限速重试 · 遇验证页即停（不绕过）",
], accent=BLUE, title_size=21, body_size=16)

# ---------------------------------------------------------------------------
# Install: column 3 — SQLite + local files/config
# ---------------------------------------------------------------------------
card(774, 412, 370, 230, "SQLite · data/rankwatch.db", [
    "refresh_runs · refresh_targets",
    "snapshots · rank_observations（名次）",
    "products · competitor_pool",
    "product_profiles · product_observations",
    "product_labels · raw_pages",
    "app_state（键值状态）",
    "WAL · schema v1 · 迁移 / 备份",
], accent=PURPLE, title_size=22, body_size=16)
card(774, 658, 370, 124, "data/ 用户数据（升级永不删除）", [
    "data/config/ 用户覆盖配置（优先加载）",
    "data/backups/ · logs/ · exports/",
], accent=PURPLE, title_size=21, body_size=16)
card(774, 798, 370, 112, "config/ 随包默认配置", [
    "boards.yaml · settings.yaml",
    "taxonomy.yaml · update.json（更新源）",
], accent=PURPLE, title_size=21, body_size=16)

# bottom rule strip inside install boundary
box(76, 982, 1068, 76, fill="#EFF6FF", outline="#93C5FD", radius=14, width=1.8)
d.rounded_rectangle(P(76, 996, 82, 1044), radius=3 * S, fill=BLUE)
text(98, 994, "发布闸门：4 个榜单 + 竞品池全部成功才整体发布；候选页失败只跳过候选。", size=18, bold=True, fill="#1E3A8A")
text(98, 1026, "周度口径：同日多次刷新只计 1 个采集日；需 ≥21 个有效历史采集日，才判「新品 / 回榜」。", size=17, fill="#334155")

# ---------------------------------------------------------------------------
# Release side cards
# ---------------------------------------------------------------------------
card(1222, 412, 230, 92, "Git 仓库 · main", [
    "测试通过 → 提交 / 打标签",
    "origin：GitHub 远程仓库",
], accent=TEAL, title_size=21, body_size=15.5)
card(1222, 520, 230, 160, "构建与签名", [
    "scripts/build_release.py",
    "full / lite / app / runtime",
    "manifest + Ed25519 签名",
    "SHA256SUMS + 发布清单",
], accent=AMBER, title_size=21, body_size=15.5)
card(1222, 696, 230, 100, "release-keys/", [
    "release-1.key 仅本机保管",
    "公钥在 bootstrap/keys/",
], accent=AMBER, title_size=20, body_size=15)
card(1472, 412, 256, 198, "release/ 发布产物", [
    "update/stable/",
    "  manifest.json + .sig",
    "  app-0.3.0.zip",
    "  runtime-…-r1.zip",
    "shower-rank-v0.3.0.zip",
    "shower-rank-v0.3.0-lite.zip",
], accent=AMBER, title_size=21, body_size=15.5)
card(1472, 626, 256, 100, "发布前验证", [
    "pytest：884 项通过",
    "update_smoke.py：端到端",
    "公私钥配对自动校验",
], accent=TEAL, title_size=20, body_size=15)
card(1222, 804, 506, 150, "更新契约（客户端强制）", [
    "① HTTPS 取 manifest → Ed25519 验签 → SHA256 / zip 校验",
    "② 事务替换程序文件；data/ 不动；改过的 config 存档",
    "③ 预检 / 健康检查失败 → 自动回滚上一版",
    "④ 仅 app-only 自动更新；新 runtime / 旧 bootstrap 需完整包",
], accent=AMBER, title_size=21, body_size=15.5)

# ---------------------------------------------------------------------------
# Arrows (draw after cards so the lines sit on top; labels after arrows)
# ---------------------------------------------------------------------------
# user -> launcher (start.bat), entering from the left edge to avoid the boundary label
arrow([(50, 252), (30, 252), (30, 470), (76, 470)], color=TEAL, width=3.4)
# user browser <-> Streamlit (loopback HTTP)
arrow([(350, 262), (388, 262), (388, 404), (700, 404), (700, 412)], color=BLUE, width=3.4, both=True)
pill(520, 396, "HTTP 127.0.0.1:8501", fg=BLUE, bg=BLUE_BG, size=15)
# launcher -> Streamlit
arrow([(378, 476), (404, 476)], color=TEAL, width=3.5)
# launcher <-> updater (gap)
arrow([(227, 544), (227, 560)], color=AMBER, width=3.2, both=True, head=8)
# updater <-> .update (gap)
arrow([(227, 718), (227, 734)], color=AMBER, width=3.2, both=True, head=8)
# updater -> data config? no; .update is the state machine.
# Streamlit -> queries
arrow([(576, 584), (576, 600)], color=BLUE, width=3.2)
# Streamlit <-> SQLite (published snapshots read)
arrow([(748, 480), (774, 480)], color=PURPLE, width=3.4, both=True, head=9)
# queries <-> SQLite
arrow([(748, 660), (774, 660)], color=PURPLE, width=3.4, both=True, head=9)
# Streamlit -> worker (left gutter at x=388): click starts / resume a run
arrow([(404, 560), (388, 560), (388, 812), (404, 812)], color=BLUE, width=3.2, dashed=True)
# worker -> sources
arrow([(576, 878), (576, 892)], color=BLUE, width=3.2)
# worker -> SQLite (writes raw pages, obs, targets, run state)
arrow([(748, 826), (760, 826), (760, 600), (774, 600)], color=PURPLE, width=3.4, head=9)
# sources <-> Amazon (HTTP fetch); route down the right gutter, then back into sources
arrow([(748, 930), (1185, 930), (1185, 328), (675, 328), (675, 318)], color=BLUE, width=3.4, both=True)
pill(925, 328, "HTTP 抓取：榜单页 / 商品详情页（限速 · 重试）", fg=BLUE, bg=BLUE_BG, size=15)
# static update source -> updater (HTTPS manifest + artifact download)
arrow([(1575, 318), (1575, 340), (20, 340), (20, 634), (76, 634)], color=AMBER, width=3.4, dashed=True)
pill(470, 342, "HTTPS 更新检查 / 下载 / 验签", fg=AMBER, bg=AMBER_BG, size=15)
# release products -> static update source (upload)
arrow([(1670, 412), (1670, 318)], color=AMBER, width=3.2)
pill(1700, 365, "上传", fg=AMBER, bg=AMBER_BG, size=14)
# git -> build
arrow([(1337, 504), (1337, 520)], color=TEAL, width=3.2, head=8)
# keys -> build (private-key signing)
arrow([(1337, 696), (1337, 680)], color=AMBER, width=3.2, head=8)
# build -> release artifacts
arrow([(1452, 552), (1472, 552)], color=AMBER, width=3.2, head=9)

# ---------------------------------------------------------------------------
# Footer / legend
# ---------------------------------------------------------------------------
d.line(P(56, 1098, 1744, 1098), fill="#D7E0EA", width=int(2 * S))
# legend swatches
d.line(P(60, 1126, 104, 1126), fill=BLUE, width=int(3.5 * S))
text(112, 1114, "运行数据流", size=16, fill=MUTED)
d.line(P(236, 1126, 280, 1126), fill=AMBER, width=int(3.5 * S))
text(288, 1114, "更新 / 发布流", size=16, fill=MUTED)
d.rounded_rectangle(P(410, 1115, 434, 1137), radius=5 * S, fill="#FFFFFF", outline=LINE, width=int(1.5 * S))
text(442, 1114, "代码模块 / 数据 / 外部系统", size=16, fill=MUTED)
text(1744, 1114, "原则：本地优先 · 数据不动 · 严格发布 · 失败可恢复 · 更新可验证回滚", size=16, fill="#64748B", anchor="ra")
text(56, 1158, "Shower Rank · 浴帘榜单研究台  |  架构总览  |  与 docs/ARCHITECTURE.md 同步维护", size=15, fill="#94A3B8")

OUT.parent.mkdir(parents=True, exist_ok=True)
final = img.resize((W, H), Image.Resampling.LANCZOS)
final.save(OUT, format="PNG", optimize=True)
print(f"wrote {OUT} ({final.width}x{final.height}, {OUT.stat().st_size} bytes)")
