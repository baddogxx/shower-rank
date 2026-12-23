# Shower Rank v0.2 · 实现与验收说明（历史记录）

> **历史文档**：本文记录 v0.2 的实现与真实网络验收（2026-12-18 / 12-21）。当前版本为 **v0.3.0**，系统架构见 [ARCHITECTURE.md](ARCHITECTURE.md)，在线更新与发布见 [UPDATE.md](UPDATE.md)；v0.3.0 的更新与测试摘要见文末“v0.3.0 补充”。
>
> 文中的测试数量（331 项）、发布产物（v0.2.0）、启动器行为与“未实现”清单均属于 v0.2 当时状态，不代表当前版本。

- 日期：2026-12-18（Asia/Shanghai）
- 对应设计：[v0.2 架构与口径](amazon-shower-curtain-rank-monitor-architecture.md)
- 当前形态：本地单用户、无定时器的 Streamlit 看板 + SQLite + 手动刷新 worker。
- 总体状态：**功能已实现，自动化测试全部通过（331 项）；2026-12-21 真实轮次 #2 已成功发布 4 个榜单（400 条名次）并通过完整榜单刷新，候选阶段遇一次验证页后跳过剩余 40 个候选（见第 4 节）。当天还修复了 Windows venv 启动器 PID 导致的“刷新一启动就中断”问题（见第 6 节）。**

## 1. 已实现功能

| 需求 | 实现 |
|---|---|
| 4 个榜单 Top100 | 浴帘套装 / 浴帘 × 热销榜 / 新品榜；每榜 2 页，各 50 条。解析权威名次、ASIN、标题、价格、评分、评分数、优惠、图片 |
| 手动刷新 | 「首页 · 刷新」→「开始刷新」；无 cron / 无后台定时；后台子进程执行，页面自动轮询进度，支持续跑与重新开始 |
| 严格完整轮次 | 4 榜全部成功 + 竞品池全部成功才发布；失败保留旧发布数据；发布前二次核验硬目标；失败/中断可仅补抓未完成目标 |
| 候选项发现 | 每个榜单最新已发布快照中不在竞品池的 ASIN；记录首次/最近出现、名次、价格等；可单个/批量加入竞品池（竞品池快照在轮次开始时锁定） |
| 竞品池持续跟踪 | 固定名单；**掉出 Top100 后仍从商品页抓取价格、评分、评分数、商品页 BSR、库存/不可售、卖家/品牌店铺**；每轮全量更新，不按增量跳过 |
| 店铺维度 | 默认按 `Sold by` 卖家分组，可切换 `品牌店铺`；另提供「卖家 + 品牌」双维度视图；每轮保存当时的 seller/brand，旧观察不因店铺变化被回写 |
| 周度新品（周口径） | 周一至周日、Asia/Shanghai；同日多次刷新只计 1 个采集日；缺日不算掉榜；`new` / `reentry` / `continuing` / `limited_history` / `unknown_transition` 五态与阈值全部按设计文档实现 |
| 浴帘类型分类 | 5 维：`form` 形态、`material` 材质/工艺、`style` 风格/主题、`features` 功能特性、`size` 尺寸；49 个标签、约 300 条正则；可解释、可选手动覆盖；周度页展示标签与命中词 |
| 周度新品页 | 选周、选榜、选状态、选类型、价格/名次范围、只看关注；导出 CSV；无 `openpyxl` 也可用纯 CSV |
| 榜单明细 | 表格/卡片视图、商品链接、类型标签、日名次、商品页价格/BSR 等，可按类型和名次筛选 |
| 类型分析 | 各类型覆盖数、新品数、新品占比、平均名次；形态×风格交叉热力图（以数值 + 色阶显示） |
| 数据安全 | SQLite WAL、发布后滚动备份、原始 HTML 保留（商品页原始 HTML 默认 14 天、榜单全保留）、数据库 schema 版本；全部数据只在本机 `data/` |
| 命令行 | `init-db / refresh [--new] [--run-id] / status / backup / export-week / pool list|add|remove` |

## 2. 代码结构

```
shower-rank/
├─ start.bat, 启动.bat       一键启动（首次自动建 .venv、装依赖；--no-browser 可不弹浏览器）
├─ config/
│  ├─ boards.yaml           4 个榜单的 id、类目、URL、每榜页数/条数
│  ├─ settings.yaml         时区、重试/间隔、周度阈值、保留/备份策略
│  └─ taxonomy.yaml         5 维关键词规则与人工覆盖词（当前版本 1.0.0）
├─ src/rankwatch/
│  ├─ app.py                Streamlit 看板（7 页；相对导入引导，可直接 streamlit run）
│  ├─ cli.py                命令行；refresh 调 RefreshService 并写日志/JSON 摘要
│  ├─ config.py             YAML 配置与路径解析（RANKWATCH_DATA_DIR / RANKWATCH_DB 可重定向）
│  ├─ models.py             Pydantic 模型（解析/周度结果）
│  ├─ db.py                 SQLite schema（11 表）、迁移与备份
│  ├─ repository.py         全部读写仓储（运行、快照、标签、竞品池、app_state）
│  ├─ sources.py            HttpFetcher / 合规边界 / 拦截识别 / 异常类型
│  ├─ parsers.py            榜单页与商品页解析（lxml）
│  ├─ gate.py               榜单完整性门禁（4 榜×2 页·100 条·连续名次·重复/页级校验）
│  ├─ taxonomy.py           规则分类器（优先级、单/多选、手动锁定、evidence）
│  ├─ weekly.py             纯函数周度状态机（compute_week）
│  ├─ refresh.py            刷新编排：准备/续跑 → 4 榜 → 竞品池 → 候选 → 原子发布
│  ├─ worker.py             worker 子进程锁、PID、日志、启动
│  └─ queries.py            只读已发布数据的看板查询层
├─ scripts/app_smoke.py     Streamlit AppTest 冒烟脚本（空库 + 合成 40 天种子）
├─ tests/                   331 项测试；真实 HTML 夹具自包含在 tests/fixtures/
└─ data/                    运行数据（首次创建；包含 raw/logs/backups/exports）
```

数据流：`Fetcher → parser → gate → Repository.save_snapshot → RefreshService 发布 → queries → Streamlit`；周度计算在 `queries` 内调用纯函数 `compute_week`，只使用已发布 run 的每日榜单状态。

## 3. 验收记录

### 3.1 自动化测试

```powershell
.venv\Scripts\python.exe -m pytest
# 331 passed in 13.67s  (exit 0，2026-12-21 最终复跑)
```

覆盖：

- `tests/test_parsers.py`（69）：真实夹具（4 榜 × 2 页 + 1 个真实商品页）解析、价格、图片、卖家/品牌店铺、商品页字段、错误类型。
- `tests/test_taxonomy.py`（223）：5 维规则、优先级、多标签、边界词、人工覆盖/锁定、版本与结构。
- `tests/test_weekly.py`（31）：7 天窗口、28 天回看、21 天有效历史、上周 4 天最低、五种状态、同日去重、跨年周、`rank_best/latest/delta`。
- `tests/test_integration_refresh.py`（1）：用真实夹具驱动完整 `RefreshService`，无网络、无真实 sleep。
- `tests/test_worker.py`（7）：Windows venv 启动器 PID 场景——接受 launcher PID 并改写为真实 worker PID、仍拒绝其他存活 worker、旧死 PID 可接管、释放只清自己的登记、launcher PID 环境变量、真实子进程经启动器 claim/release。

### 3.2 集成场景（真实夹具 + 假 Fetcher）

`tests/test_integration_refresh.py` 按顺序验证：

1. 4 个榜 × 2 页 = **400 条权威名次**，全部完整后发布；同时验证竞品池 1 个 ASIN 的商品页观察写入。
2. 候选商品页被拦截（软失败）：不阻塞发布，候选目标标为失败/跳过；首周周度 400 行全部如实显示「历史不足」。
3. 同日再次手动刷新：产生第 2 轮并发布；同一天只计一个采集日。
4. 模拟榜单被拦截：第 3 轮 `failed`、`snapshots` 为 0、**`published_run_id` 仍指向上一次成功轮次（第 2 轮）**；周度只看到 1 个发布日。
5. 解除拦截后 `refresh(force_new=False)` 继续第 3 轮：同一 run id 变为 `published`，4 个快照、400 条名次、仍共 3 轮、共 12 个快照、无重复。

### 3.3 看板 AppTest 冒烟

```powershell
.venv\Scripts\python.exe scripts\app_smoke.py
```

结果（2026-12-18）：

- 空库：7 个页面全部 `exceptions=0`；首页/竞品池/数据页正常显示空态与操作入口。
- 合成 40 天历史（4 榜 × 5 个模拟 ASIN，覆盖新品/回榜/持续在榜、类型标签、竞品池）：
  - 周度新品：1 个表格（默认上一完整周，含新上榜/回榜/持续）
  - 榜单明细：1 个表格（表格/卡片视图）
  - 候选项：1 个表格；竞品池：2 个表格；类型分析：2 个表格；数据与设置：3 个表格
  - 所有页面 `exceptions=0`。
- 说明：冒烟测试是**合成数据**，不是真实采集结果；仅验证展示/交互/口径链路。

### 3.4 真实启动

已通过 `start.bat --no-browser` 启动本地 Streamlit 服务，`http://127.0.0.1:8501/_stcore/health` 返回 `200 ok`；启动脚本默认监听 `127.0.0.1`，不会对外暴露。真实刷新结果见下一节。

## 4. 真实网络与反爬情况（重要）

### 4.1 2026-12-18 探测

1. `GET https://www.amazon.com/gp/bestsellers/home-garden/13749881/` → HTTP 200，492,412 bytes，识别 50 个商品位、30 张完整卡片，`entries=50, cards=30, warnings=[]`（完整榜单解析正常；另 20 个是纯文本条目）。
2. `GET https://www.amazon.com/dp/B08CRPWQHB` → HTTP 200，但只有 3,781 bytes，页面标题为 “Click the button below to continue shopping”，包含 `/errors_page/validateCaptcha` 表单 → 识别为 **Bot/CAPTCHA 拦截页**。
3. 之后再请求榜单页也返回同一拦截页（包括共享同一个 httpx client 的情况）。

### 4.2 2026-12-21 真实轮次 #2（最终结果）

- 轮次 #2：2026-12-21 22:49:37 开始，修复 PID 问题后于 22:51:54 继续，**23:12:49 发布**（本地时间；数据库存储为 UTC 14:49:37Z → 15:12:49Z），最终状态 `published`。
- 发布内容：**4 个榜单快照、400 条榜单名次**（`us.13159327011.bestsellers / new_releases`、`us.13749881.bestsellers / new_releases` 各 1 个快照、各 100 条）。
- 目标共 404 个：**ok=361、failed=3、skipped=40**。其中 361 个成功目标 = 4 个榜单 + 357 个候选商品页。
- 候选阶段 400 个目标：357 成功；2 个 `AsinMismatchError`（`B0HMRGGYYM` 返回 `B0D8QKMF7T`，`B0HN587KWL` 返回 `B0HN59FGXG`）；1 个 `B0HT3FKHNG` 遇到 `BlockedError` 验证页后停止后续候选，剩余 40 个候选被标 `skipped`。候选商品页是软目标，**不阻塞发布**，本轮已整体发布。
- 数据量：`data/rankwatch.db` 约 745MB（候选商品页原始 HTML 占主要部分），发布时自动备份到 `data/backups/rankwatch-20261221-151249.db`。
- 首日真实榜单只有 1 个采集日；周度页会如实显示「历史不足」，需继续逐日手动刷新累积。

### 4.3 结论与边界

**完整榜单刷新已经实际跑通一次**；但 Amazon 反爬仍是实时采集的主要不确定性，且商品页（竞品/候选）比榜单页更容易触发验证。工具的处理是：识别验证页 → `BlockedError` → 立即停止、不重试、不绕过验证码、不伪造数据；硬目标（4 个榜单或竞品池成员）失败则整轮不发布，旧数据保持可读；候选阶段被拦截则提前结束候选并仍发布已完成榜单。要获得稳定数据，需要：

- 在 Amazon 放行的合规网络环境重试；
- 或接入官方产品广告 API / 你有授权的数据服务，替换 `sources.py` 的 Fetcher 实现（核心解析、门禁、仓储、周度逻辑均不变）。

**未实现**（不在当前个人单机版范围）：验证码破解、代理池、Cookie 池、登录态抓取、自动定时、团队账号、消息通知、Windows 安装包。另：`raw HTML` 解析依赖亚马逊当前页面结构；若后续改版，需更新 `parsers.py` 与对应夹具测试。

## 5. 首次使用清单

1. 双击 `start.bat`（或 `启动.bat`）→ 浏览器打开 `http://127.0.0.1:8501`。
2. 「首页 · 刷新」→ 开始刷新（若被 Amazon 拦截，看错误原因；失败不会污染已有数据）。
3. 首次完整刷新后：在「候选项」查看新发现商品，把要跟踪的 ASIN 加入竞品池；「竞品池」页分组、看板。
4. 每天（或你想更新时）手动点一次刷新。前 21 个有效采集日周度页会显示「历史不足」，之后「周度新品」给出新品/回榜结论。
5. 常用备份：`data/backups/`；导出：周度页「导出 CSV」或 CLI `export-week`；数据类型与搜索筛选在对应页面。

## 6. 2026-12-21 修复记录：Windows venv 启动器 PID 导致刷新一启动即中断

**现象**：用户点「继续本轮」后，页面短暂显示「上一轮未完成 · 轮次 #2」，随后日志报
`RuntimeError: 已有刷新进程在运行（PID 19112），请等待它结束`，worker 约 2 秒后退出，UI 显示“进程中断，本轮可继续”。

**根因**：Windows 上 `.venv\Scripts\python.exe` 是 venv 启动器；`Popen` 拿到的是启动器 PID，而真正执行 `rankwatch.cli` 的是它的解释器子进程，PID 不同。旧逻辑把启动器 PID 登记为 worker_pid；子进程 `claim_worker()` 发现“该 PID 还活着且不是自己”，误判为另一个 worker 正在运行，于是拒绝启动并退出。每次点击刷新都会复现。

**修复**：

- `worker.py`：UI 启动 worker 时设置 `RANKWATCH_WORKER_FROM_UI=1`；子进程通过 `os.getppid()` 识别同一启动器 PID，`claim_worker(launcher_pid=...)` 允许接管该 PID 的登记并写成自己的真实 PID；`release_worker` 只在登记仍属于自己/启动器时清理；父进程写回启动器 PID 前检查子进程是否已完成 claim，避免覆盖真实 PID。
- `cli.py`：`cmd_refresh` 读取 `launcher_pid_from_env()` 传给 `claim_worker` / `release_worker`。
- `tests/test_worker.py`：新增 7 项测试，其中一项真实启动子进程，复现“父进程先登记启动器 PID → 子进程 claim → 写入真实 PID → 退出清理”。

**验证**：

- `pytest`：**331 passed**（原 324 + 新增 7）。
- 2026-12-21 22:51（Asia/Shanghai）修复后，用户在页面点击「继续本轮」：日志显示 `start worker for run 2` → 4 个榜单全部 `ok`（`snapshots=4`）→ 进入候选商品页逐一补画像，已连续成功（首次查询 16/404，worker 真实 PID 34256、`app_state.worker_pid` 一致），不再出现“已有刷新进程在运行”。
- 注意：首次刷新时竞品池为空、4 榜共约 400 个候选 ASIN，需要逐个抓取商品页，因此候选阶段耗时较长（按约 3 秒/个估计 15–25 分钟）；页面会显示进度，属预期行为，不是卡死。后续轮次只补新增候选。
- **最终结果**：轮次 #2 于 23:12:49 发布成功，最终 `ok=361 / failed=3 / skipped=40`（共 404 个目标），4 个榜单快照、400 条名次；`worker_pid` 已清空。具体见第 4.2 节。

## 7. 便携发布包：没有系统 Python 也能开箱运行

**背景**：首次用 `git archive` 打出的轻量包（约 1.6 MB）只包含源码/配置/文档，需要对方电脑安装 Python 3.11+。在干净目录中冷启动实测失败：本机 `py` 不存在，`python` 只有 Microsoft Store 的占位程序，`start.bat` 报“Python 3.11+ was not found”后退出。为满足“发给别人用”，最终交付**内置便携 Python 的全量包**，同时保留轻量包作为备选。

**完整包结构**：在源码包基础上增加 `.runtime/python/`（Python 3.12.10 官方 Windows embeddable 发行版）。`python312._pth` 设为：

```
python312.zip
.
Lib\site-packages
..\..\src
import site
```

依赖（与 `requirements.txt` 一致，含 `streamlit/pandas/lxml/httpx/PyYAML/pydantic/openpyxl` 及测试所用 `pytest`）通过主环境 `pip --target` 安装进 `.runtime/python/Lib/site-packages`；项目本身不安装 editable，靠 `._pth` 的 `..\..\src` 导入。`.runtime/` 已加入 `.gitignore`，不进入 Git 历史，只进入完整 zip。

**`start.bat` 的启动优先级**：

1. `.runtime\python\python.exe` 存在 → 直接用它，跳过 Python 检查与依赖安装，`start.bat` 打印 `Using bundled portable Python runtime.`；
2. 否则用已有 `.venv\Scripts\python.exe`；
3. 否则尝试 `py -3 -m venv .venv` / `python -m venv .venv`，失败时给出“源码/lite 包需 Python 3.11+，或使用完整包”的提示；
4. 非 `.runtime` 模式下才检查/安装依赖（清华镜像优先，官方 PyPI 回退，可用 `RANKWATCH_PIP_INDEX` 覆盖）。

**验证（2026-12-21）**：

- 主 `.venv`：`pytest` **331 passed in 3.42s**；`tests/test_worker.py` 7 passed。
- 便携运行时（`.runtime\python\python.exe`）：`pytest` **331 passed in 3.34s**；`scripts/app_smoke.py` 的 7 个页面在空库与合成历史两种状态下全部 `exceptions=0`。
- 冷启动：把完整目录复制/解压到干净位置（无 `.venv`、无 `py`/真实系统 Python），执行 `set RANKWATCH_PORT=8502` 后 `start.bat --no-browser` → 输出包含 `Using bundled portable Python runtime.`，`/_stcore/health` 返回 **200 ok**，根页面 200。验证后已停止测试服务。
- 兼容性修正：`tests/test_worker.py` 的“真实子进程 PID”测试原先假设 `Popen.pid == 启动器 PID`（venv `.exe` 成立），便携版 `python.exe` 直接执行时不成立；已改为同时接受两种解释器形态，主 `.venv` 与便携运行时均通过。

**发布产物**（位于工作区 `release/`，不进 Git）：

- `shower-rank-v0.2.0.zip`：完整包（Windows x64，内置便携 Python 3.12.10 + 全部依赖 + 源码/文档），解压后双击 `start.bat` 即可。
- `shower-rank-v0.2.0-lite.zip`：轻量包（由 `git archive` 导出，约 1.6 MB），需要对方自备 Python 3.11+，首次联网装依赖。
- 完整包不包含 `data/`、`.venv/`、`.git/`、测试缓存；对方首次打开是空库。Git 仓库以 `main` + 标签 `v0.2.0` 保存源码版本。

---

## 附：v0.3.0 补充（2026-12-23）

- v0.3.0 在 v0.2 的业务功能之上加入 `bootstrap/` 启动/更新器、Ed25519 签名清单与静态更新源、完整包 / lite 包、内置便携运行时 `.runtime`（完整包）及更新回滚。业务数据口径（4 榜、周度、分类、竞品池）不变。
- 自动化测试：全量 `pytest` **884 项通过**；Streamlit AppTest 冒烟覆盖 7 个页面（空库与合成历史）。
- 更新验收：`scripts/update_smoke.py` 完成静态校验与本地端到端演练（0.3.0 → 0.3.1 临时验收源：应用更新、runtime 替换、配置迁移、篡改验签失败、回滚）；临时验收源已清理。完整规则见 [UPDATE.md](UPDATE.md)。
- 当前系统架构、模块职责、数据流与数据模型见 [ARCHITECTURE.md](ARCHITECTURE.md)。以上 v0.2 正文中的测试数、产物版本和“未实现”清单为历史记录。
