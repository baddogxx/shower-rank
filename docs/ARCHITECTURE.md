# Shower Rank v0.3.0 · 系统架构

> 适用版本：**v0.3.0**（`VERSION` 与 `bootstrap/VERSION` 为 0.3.0，数据库 schema 为 1）。
> 本文描述当前落地的系统架构、运行流程、数据模型与在线更新机制。
> 在线更新的协议细节与发布操作见 [在线更新与发布指南](UPDATE.md)；v0.2 时期的需求调研、周度口径推导与分类设计保留在 [架构设计定稿（v0.2 底稿）](amazon-shower-curtain-rank-monitor-architecture.md)。两者不一致时，以当前实现和本文为准。

![Shower Rank v0.3.0 系统架构总览](assets/architecture-overview.png)

> 读图：蓝线是运行期数据流（浏览器 → 本地看板 → 刷新 Worker → Amazon / SQLite → 看板）；橙线是更新数据流（Git 提交 → 构建与签名 → HTTPS 静态源 → 启动器 / 更新器）。左侧浅蓝边界是使用者的本机安装目录，右侧浅黄边界是发布者维护的仓库与发布产物。图的生成源码在 `scripts/render_architecture.py`。

## 1. 一页看懂

Shower Rank 是一个**本地优先、手动刷新、按轮发布**的亚马逊美国站浴帘榜单研究工具，面向个人使用者，并可由发布者打包分发给他人。

- **监测对象**：4 个榜单 —— 浴帘套装、浴帘两个类目各自的 **Best Sellers（热销榜）** 与 **New Releases（新品榜）**，每榜 Top 100。
- **怎么更新数据**：使用者点击「开始刷新（手动）」；程序启动独立 Worker 采集，页面通过本地 SQLite 显示进度。没有任何后台定时器。
- **什么时候可见**：4 个榜单全部通过完整性门禁，且竞品池全部拿到最新结果后，整轮才一次性发布；硬目标失败则保留上一轮已发布数据，可修复后继续本轮。
- **能分析什么**：每周新品 / 回榜 / 持续在榜 / 历史不足、周内最佳与最新名次、价格评分等变化、5 维浴帘类型筛选、竞品池掉出 Top 100 后的持续跟踪。
- **数据在哪里**：全部在每位使用者本机的 `data/`（SQLite + 原始页 + 日志 + 备份 + 导出），不上传云端。每个使用者的数据互相独立，没有中心数据库。
- **怎么分发给他人**：发布者用 `scripts/build_release.py` 生成完整包 / 轻量包 / 更新源；更新源是**带 Ed25519 签名的静态清单 + zip**，启动器负责验签、下载、切换、健康检查与自动回滚。**使用者侧不需要服务器**，只需发布者把静态更新源托管到 HTTPS。

## 2. 运行单元与进程模型

| 运行单元 | 入口 | 职责 | 关键约束 |
|---|---|---|---|
| 启动托管器（launcher） | `start.bat` → `bootstrap/launcher.py` | 选择运行时、单实例锁、启动前检查/应用更新、拉起 Streamlit、健康检查、失败回滚、响应重启请求 | 独立于业务代码；固定从安装根启动；只绑定本机管理页面 |
| 看板（UI） | Streamlit 进程运行 `src/rankwatch/app.py` | 7 个页面、筛选、导出、发起/续跑刷新、调用更新面板 | **不直接访问 Amazon**；只读已发布数据；不把长任务放在页面回调里 |
| 刷新 Worker | 独立子进程：`python -m rankwatch.cli refresh --run-id N`（由 `worker.spawn_refresh_worker` 启动） | 驱动一轮刷新状态机：4 榜、竞品池、候选画像；重试、门禁、发布/失败 | 同一时刻只允许一轮；所有进度写 SQLite；被中断后可续跑 |
| 数据访问层 | `src/rankwatch/db.py`、`repository.py`、`queries.py`、`weekly.py` | SQLite schema / 迁移、领域读写、只读查询、周度纯函数计算 | 只有已发布轮次参与分析与页面展示 |
| 取数与解析 | `sources.py`、`parsers/board.py`、`parsers/product.py`、`gate.py` | HTTP 抓取、拦截页识别、榜单页 / 商品页解析、完整性门禁 | 串行、低频、失败不伪装成空数据；不绕过验证码 |
| 更新器（bootstrap） | `bootstrap/updater.py`、`updater_cli.py`、`bootstrap/keys/release-1.pem` | 访问更新源、验签、校验、下载暂存、事务应用、回滚 | 与 `rankwatch` 包解耦；只信任本地公钥；不改 `data/` |
| 发布工具（源码仓库内） | `scripts/build_release.py`、`scripts/update_server.py`、`scripts/update_smoke.py` | 构建完整/lite 包与更新产物、签名、发布冒烟、本地只读更新源演练 | 不进发布包；私钥不进入仓库与安装包 |

**进程关系**：`start.bat` 以安装目录里的 `.runtime\python\python.exe` 优先（lite/源码包则回退 `.venv`），运行 `bootstrap/launcher.py`；launcher 再启动 Streamlit 子进程（默认 `127.0.0.1:8501`，可用 `RANKWATCH_PORT` 改变端口）。刷新时，UI 只负责创建/续接 `refresh_runs` 轮次并启动 Worker 子进程；Worker 以 `run_id` 为边界读写 SQLite，UI 每秒左右轮询数据库展示进度。**SQLite 是 UI 与 Worker 之间的进度通道和事实来源。**

**状态目录**：

- `config/`：随包默认配置（`boards.yaml`、`settings.yaml`、`taxonomy.yaml`、`update.json`）。
- `data/`：`rankwatch.db`、`config/`（用户覆盖）、`logs/`、`backups/`、`exports/`。`data/` 在更新时永不被替换。
- `.update/`：更新器状态（`state.json`、`pending.json`、`staged/`、`downloads/`、`installed.json`、回滚快照、`launcher.log` 等）。
- `.runtime/`：完整包内置的便携 Python 3.12 运行时；lite/源码包不含此目录。
- `.venv/`：lite/源码包首次启动时自动创建的虚拟环境（不进 git，也不进发布包）。
- `bootstrap/keys/`：随包分发的更新验签公钥（当前为 `release-1.pem`）。

## 3. 设计目标与边界

| 目标 | 架构手段 |
|---|---|
| 手动、可控、无隐藏任务 | 只有首页按钮可触发抓取；无 cron / 调度器；刷新 Worker 按需启动；周度指标按需从已发布快照派生 |
| 数据可信、不半新半旧 | 原始页先归档；榜单完整性门禁；一轮刷新所有硬目标成功才整体发布；报告查询只读已发布轮次 |
| 竞品掉榜仍可追踪 | 竞品池是用户手动维护的固定名单；每轮都抓商品页并写 `product_observations`；不依赖商品是否仍在 Top 100 |
| 周度结论不制造“假新品” | 按自然日去重、漏刷日不算掉榜、28 天回看、21 个有效历史日门槛、回榜与新品分开、历史不足显式降级 |
| 分类可解释、可校正 | `taxonomy.yaml` 的关键词规则 + 命中证据 + 人工锁定；标签带 `taxonomy_version`，可重算 |
| 对分发友好 | 完整包自带便携 Python 运行时；lite 包可自建 `.venv`；签名在线更新；数据与程序解耦；回滚快照 |
| 克制与合规 | 低频、单并发、带退避重试；验证码/机器人拦截页立即停止，不绕过、不代理轮换、不伪造身份 |
| 换数据源不伤业务 | `sources.Fetcher` 协议隔离；刷新引擎只依赖 `fetch()` 与解析/门禁接口；周度与分类不感知来源 |

**非目标（当前版本不做）**：登录/账号/团队权限、云端同步、多站点（仅 Amazon 美国站）、自动定时抓取、验证码破解/代理池、多镜像 CDN/断点续传更新、增量补丁更新、后台自动更新 bootstrap/运行时（新运行时需使用者手动确认或使用新版完整包）。

## 4. 一次手动刷新的数据流

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant UI as Streamlit 看板
    participant DB as SQLite
    participant W as 刷新 Worker
    participant F as Fetcher / Parser
    participant A as Amazon 美国站
    U->>UI: 点击「开始刷新 / 继续本轮」
    UI->>DB: 创建 refresh_run + refresh_targets（或续接未完成轮）
    UI->>W: 启动独立子进程 cli refresh --run-id N
    loop 刷新期间（约每秒）
        UI->>DB: 读取目标进度 / worker 状态 / 最近错误
    end
    W->>F: 串行抓取 4 个榜单各 2 页
    F->>A: HTTP GET
    A-->>F: HTML
    F->>DB: 原始页入 raw_pages → 解析 → 门禁 → 写本轮 snapshots / rank_observations
    alt 4 榜全部通过门禁
        W->>DB: 生成第二阶段：竞品池（硬目标）+ 候选画像（软目标）
        W->>F: 按 ASIN 去重，逐个抓商品页
        F->>A: HTTP GET
        A-->>F: 商品页
        F->>DB: 原始页 → 解析 → product_profiles / product_observations（竞品池）
        alt 所有竞品池成员均拿到最新结果
            W->>DB: 事务发布：run=published，app_state.published_run_id=N；标签重算
        else 有硬目标失败
            W->>DB: run=failed；旧发布保持不变；可点「继续本轮」只补失败/未完成目标
        end
    else 任一榜单失败
        W->>DB: run=failed；不进入第二阶段；旧发布保持不变
    end
    UI->>DB: 发现 published_run_id 变化 → 展示新一轮
```

### 4.1 阶段与规则

1. **准备**：若已有当前未完成轮次（`failed`/`interrupted`），首页提供「继续本轮」，只重抓失败/未完成目标；也可放弃并重新开始。新轮次在开始时冻结竞品池快照，生成目标清单并写入 `refresh_targets`。刷新进行中新增的竞品从下一轮开始生效。
2. **榜单阶段**：按 `config/boards.yaml` 顺序抓取 4 个榜单（每榜 2 页）。原始 HTML 写入 `raw_pages`，记录 URL、HTTP 状态、时间、SHA256 等；解析后合并并进行**硬门禁**：两页都成功；每页恰好 50 条；第 1 页名次 1–50、第 2 页 51–100；合并后 100 个唯一 ASIN、100 个唯一名次；ASIN 符合 `^[A-Z0-9]{10}$`。标题/价格/评分等可空字段不参与门禁，只记录字段覆盖率与警告。
3. **第二阶段目标**：只有 4 榜全部通过后才会生成与执行。
   - `pool_asin`（硬目标）：`competitor_pool` 中所有未移除的 ASIN，不要求仍在榜；拿到 `ok` / `unavailable` / `not_found` 等明确结果才算完成。
   - `candidate_profile`（软目标）：本轮 4 榜中出现、且尚无 `ok` 或终止画像的 ASIN；只补全店铺/品牌等画像，不写入竞品观察。失败不阻塞发布，下轮自动重试；候选加入竞品池后从下一轮成为硬目标。
   - 同一 ASIN 在本轮只抓一次商品页；若同时是竞品池成员和待补全候选，一次抓取同时满足两者。
4. **重试与停止**：网络错误/超时/429/5xx 等可重试错误按配置退避重试（每目标最多重试 2 次，指数退避 0.8–5s，带抖动）；识别到验证码/机器人拦截页（`BlockedError`）立即停止后续请求，不把拦截当作“商品下架/掉榜”。超时、结构异常、ASIN 不一致属于失败，不是“空数据”。
5. **发布与可见性**：成功目标的结果按轮写入数据库；分析查询只从已发布轮次读取。只有 4 榜全过门禁且所有竞品池目标有明确结果，`refresh_runs.status` 才原子改为 `published`，并更新 `app_state.published_run_id`、`finished_at`、`published_at`，同时记录覆盖摘要。失败轮不改变当前发布指针；页面继续展示上一轮完整数据。已成功目标的原始页与目标状态保留，续跑不重复抓取已完成目标。
6. **轮次状态**：`running`（运行中）、`published`（已发布）、`failed`（有硬目标失败，可续跑）、`interrupted`（进程异常退出/中断，可续跑）。续跑只补 `pending`/`failed` 目标；冻结的竞品池快照不因重跑而改变。

**采集节奏默认值**（`config/settings.yaml`）：单并发；榜单页最小间隔 1.5s；商品页最小间隔 1.0s；HTTP 超时 30s；遇到拦截立即停止。保留策略：榜单原始页全部保留；商品页原始页保留 14 天；失败目标原始页保留；自动备份保留 7 份。现实网络下 Amazon 对商品页更易拦截；详细实测记录见 [实现说明](IMPLEMENTATION.md) 与 README 的“已知限制”。

## 5. 在线更新架构（v0.3.0）

在线更新解决的是“**别人也装了这份软件，发布新版本后如何安全地让他们的程序更新**”。它不经过应用服务器：发布者把静态文件放到任意 HTTPS 静态空间，客户端直接读取。

### 5.1 信任链与更新源

```mermaid
flowchart LR
  G["Git 仓库 main<br/>测试通过 → 提交 → 打标签"] --> B["scripts/build_release.py<br/>构建 full / lite / app / runtime"]
  K["release-keys/release-1.key<br/>（仅发布者本机，不进 git）"] --> B
  B --> S["release/update/stable/<br/>app-&lt;version&gt;.zip<br/>runtime-&lt;id&gt;.zip<br/>manifest.json + manifest.json.sig"]
  S --> H["HTTPS 静态更新源<br/>（OSS / COS / S3 / Pages / nginx 等）"]
  H -->|"HTTPS GET manifest → .sig → zip"| U["bootstrap/updater.py<br/>Ed25519 验签 · SHA256 校验 · 事务替换"]
  U --> R["本机安装目录<br/>VERSION / src / config / docs / README / 使用说明"]
  U -->|"回滚快照 / DB 备份 / 配置迁移"| D[".update/ 与 data/（data 永不替换）"]
```

- **签名对象**：`manifest.json` 的原始字节；算法 **Ed25519**。`manifest.json.sig` 为单行 Base64（89 字节含换行）。
- **信任根**：安装目录的 `bootstrap/keys/<key_id>.pem`（当前 `release-1`），随包分发并提交在 git。私钥只在仓库外的 `release-keys/release-1.key`，不进 git、zip 或 release 目录；丢失私钥后无法再为现有客户端发布被信任的更新。
- **更新源布局**：`manifest_url` 指向静态目录的 `manifest.json`；签名固定在同目录 `manifest.json.sig`；`app.file`、`runtime.file` 是相对同目录的文件名。**正式环境必须 HTTPS**，只有回环地址（`127.0.0.1`/`localhost`/`::1`）允许 HTTP 供本地演练。若使用不支持同目录大文件托管的平台（如仅 Releases 资产），需保证最终 URL 与 manifest 同目录文件名规则可解析，或简单放在同一静态目录。
- **清单（schema=1）主要字段**：
  - `product="shower-rank"`、`channel`、语义化 `version`、`published_at`、`notes`、`key_id`；
  - `min_bootstrap`：本地 `bootstrap/VERSION` 低于它则要求完整包；
  - `db_schema`：若本地 DB `user_version` 大于它则拒绝（防止旧程序打开新库）；
  - `app{file, sha256, size}`、`runtime{id, file, sha256, size}`。
- **校验顺序**：manifest ≤2MB 且 URL 合法 → 读取公钥对原始字节验签 → 结构校验 → 频道一致 → 版本/bootstrap/runtime/db 判定 → 下载（文件大小与 SHA256 校验，边下边算）→ 解压校验（条目数 ≤60000、解压总大小 ≤2GB、无绝对路径/`..`/符号链接/重复条目、app 内 `VERSION` 与清单一致、runtime `id` 一致）→ 写 `pending.json` 并进入 `staged`。任一步失败立即终止，不修改已安装文件。

### 5.2 什么时候自动、什么时候手动

| 条件 | 客户端行为 |
|---|---|
| `manifest.version <= 当前 VERSION` | `up_to_date`；不更新、不降级 |
| 本地 DB `user_version > manifest.db_schema` | `error` 拒绝（需新版完整包或恢复旧备份） |
| `bootstrap/VERSION < min_bootstrap` | `requires_full_package`，提示下载新版完整包 |
| 已装 `.runtime` 且 `runtime.id` 不同、清单未提供 runtime 文件 | `requires_full_package` |
| 已装 `.runtime` 且 `runtime.id` 不同、清单提供 runtime zip | `available`，`needs_runtime=True`；**不静默下载大运行时**，由用户在界面/CLI 触发 |
| 已装 `.runtime` 且 `runtime.id` 相同 | `available`，`needs_runtime=False`，只更新 app |
| lite 安装（无 `.runtime`） | `available`，`needs_runtime=False`，只更新 app，不创建 `.runtime` |

**启动器流程**（`start.bat` → `bootstrap/launcher.py`）：

1. 确保 `.update/installed.json` 存在；单实例锁；读取 `RANKWATCH_HOME` 等。
2. 若用户未传 `--no-update`，执行 `prepare_startup_update()`：已有 `pending.json` 且版本更高 → 直接应用（来源 `pending`）；否则若配置了 `manifest_url` 且 `auto_check=true`，执行检查；`available` 且不需要新 runtime → 自动下载暂存、应用（来源 `auto`）；`needs_runtime=True` 或 `requires_full_package` → 不自动应用，留待手动处理；网络/校验错误只记录并继续启动旧版。
3. 若刚应用了更新，做新版本预检（最长 180s）；失败自动回滚。
4. 启动 Streamlit 并等待健康检查（最长 50s）；若启动失败且本次刚应用更新，自动回滚并重启旧版。
5. 运行期间每 0.4s 轮询 `.update/restart.request`；页面写入该请求后，launcher 停掉当前子进程、应用 pending 再重启。

**界面与 CLI**：看板「数据与设置 → 软件更新」提供检查、下载/暂存、重启并更新、回滚；刷新 worker 存活时禁止重启/应用（`worker_alive` 检查），可等本轮结束或关闭后重新运行 `start.bat`。无界面可执行 `bootstrap/updater_cli.py` 的 `status` / `check` / `stage` / `apply` / `rollback`（支持 `--json`、`--manifest-url`、`--keys-dir`）。状态保存在 `.update/state.json`，关键字段有 `state`、`last_error`、`latest_version`、`needs_runtime`、`last_apply` 等；启动器日志在 `.update/launcher.log`。

### 5.3 应用事务与回滚

`apply_staged()`（由 launcher 在停掉应用后调用，或 CLI 在无 worker 时调用）：

1. 校验 `pending.json` 与暂存树、目标版本高于当前版本；检查数据库 schema 与磁盘空间（至少 `db_size + 8MB`）。
2. **保留用户配置**：根据 `.update/installed.json` 的 `config_hashes`，对用户改过的 `config/<name>` 复制到 `data/config/<name>`（若那里已有不同内容则先备份到 `data/config/.backup/`）；未改动的配置随新版更新。
3. 若 DB schema 将升级，先用 SQLite backup API 备份到 `data/backups/pre-update-<旧>-to-<新>-<时间戳>.db`。
4. 写 `.update/rollback/meta.json` 与 `previous/` 快照；用 `os.replace` 把受管条目（`VERSION`、`src`、`config`、`docs`、`README.md`、`使用说明.txt`，和需要时的 `.runtime`）整体换入；**不触碰 `data/`、`.venv/`、`bootstrap/`**。
5. 更新 `.update/installed.json`，记录 `previous_version`；清理暂存；若任一步异常，立即用旧快照恢复并标记 `rolled_back`。
6. 自动回滚触发点：apply 内部失败、新版本预检失败、新版本启动健康检查失败。失败的新版本文件保留在 `.update/rollback/failed_new/` 供排查；回滚快照只保留最近一次。

**启动器回滚不会恢复数据**：更新过程本身不改 `data/`；若未来 schema 升级需要回滚数据库，应使用对应的 `pre-update-*.db` 备份（由更新/排障流程处理），并确保旧程序能识别旧 schema。当前 schema=1，v0.3.0 的更新不发生 schema 变化。

### 5.4 发布者如何启用在线更新

1. 在发布前把正式更新源地址写入配置（三选一，优先级从低到高）：
   - 仓库 `config/update.json` 的 `manifest_url`（随包默认，升级受管；修改后重新构建并发布）；
   - 使用者/运维写入 `data/config/update.json`（升级保留、优先级更高，推荐不改包）；
   - 临时环境变量 `RANKWATCH_UPDATE_URL`。
   同时 `channel` 要与更新源一致（默认 `stable`）。
2. 运行 `scripts/build_release.py build` 生成 `release/update/stable/` 与完整/lite 包；运行 `scripts/update_smoke.py` 验证签名、下载、替换、配置迁移、篡改拒绝与回滚。
3. 上传顺序：先上传 `app-*.zip`、`runtime-*.zip`（以及 full/lite 安装包到下载页）→ 再上传 `manifest.json.sig` → **最后上传 `manifest.json`**（清单切换即发布生效）。建议 manifest/sig 设 `no-store`，zip 用带版本/id 的长缓存；保留上一版完整包与更新源备份。
4. **本仓库默认 `config/update.json` 的 `manifest_url` 为空**：未配置时客户端不联网检查（`not_configured`），本地演练与验收使用本地只读服务器。正式对外分发前，发布者需将 `release/update/stable/` 托管到 HTTPS 并配置上述地址；当前仓库不包含公网托管服务本身。

**限制**：仅 Windows x64；无增量更新/无自动降级；bootstrap 自身不自动更新（需新完整包）；`min_bootstrap` 只做提示；自动更新只限应用层（app-only）；更新快照只保留最近一次；`config/update.json` 是受管文件，用户配置应放 `data/config/update.json`；`data/config/boards.yaml` 目前只保留不加载。完整规则见 [UPDATE.md](UPDATE.md)。

## 6. 数据模型与存储

### 6.1 SQLite 表分组（schema 1，11 张表）

| 分组 | 表 | 作用与关键约束 |
|---|---|---|
| 状态 | `app_state` | `key → value` 键值状态：当前发布轮次 `published_run_id`、worker 相关状态等 |
| 商品目录 | `products` | 所有见过的 ASIN（主键，长度 10）、标题/品牌/首次与最近出现信息 |
| 竞品池 | `competitor_pool` | 用户手动加入的固定关注名单；以 `removed_at IS NULL` 表示当前有效，保留移出历史；与 `products` 一对一 |
| 轮次 | `refresh_runs` | 每次手动刷新的轮次：`report_date`、`status`、开始/完成/发布时间、错误摘要、覆盖摘要 |
| 目标 | `refresh_targets` | 一轮内的 `board` / `pool_asin` / `candidate_profile` 目标、是否硬目标、状态（pending/ok/failed/skipped）、重试次数与错误。是进度条与续跑的事实来源 |
| 原始页 | `raw_pages` | 榜单/商品原始响应（BLOB）、URL、HTTP 状态、抓取时间、SHA256、所属 run/board/asin。原始页先归档再解析 |
| 榜单快照 | `snapshots` | 一轮 × 一榜的已通过门禁快照；记录 `report_date`、页数、有效条数、解析器版本、字段覆盖率与警告 |
| 榜单条目 | `rank_observations` | 快照内名次、ASIN、标题、卡片价格、评分、评分数、徽章、图片等；主键 `(snapshot_id, asin)`，名次唯一 |
| 商品画像 | `product_profiles` | 每个 ASIN 的最近一次已知画像：店铺、品牌、价格、评分、BSR、库存、画像状态（pending/ok/terminal/failed） |
| 商品观察 | `product_observations` | 竞品池每个 ASIN 每轮一条：结果（ok/unavailable/not_found）、价格/优惠/评分/BSR/库存、卖家店与品牌店、原始页引用；`UNIQUE(run_id, asin)` |
| 类型标签 | `product_labels` | ASIN × 分类体系版本 × 维度 × 标签；含是否主标签、置信度、方法 `rule`/`manual`、命中证据 `evidence_json`、是否锁定 |

### 6.2 关键不变量

- **轮次血缘**：快照、榜单条目、商品观察、原始页、目标都挂在 `run_id` 下。页面与周度计算只取 `refresh_runs.status='published'` 的轮次；失败轮次的数据不会被分析页使用（保留用于排障与续跑）。
- **按轮发布**：`refresh_runs.status='published'`、`published_at` 与 `app_state.published_run_id` 的切换是可见性的原子边界。
- **历史保留**：快照和观察只追加；同一轮 × 同一榜只有一份快照（`UNIQUE(run_id, board_id)`），同一轮 × 同一 ASIN 只有一条商品观察（`UNIQUE(run_id, asin)`）。
- **店铺是观察属性**：商品页同时解析 **卖家店**（Sold by）与 **品牌店**（Visit the Store），以 `seller_store_*` / `brand_store_*` 同时写入画像与观察；界面默认按卖家店分组、可切换品牌店。店铺不是商品的永久属性，历史观察保留当时值。
- **竞品池掉榜仍跟踪**：竞品池目标是每轮必抓的 `pool_asin`，其数据写入 `product_observations`；榜单名次只在 ASIN 进入 Top 100 时才有 `rank_observations` 记录。掉榜不等于缺失：商品页仍返回价格、评分、BSR、库存、店铺等指标（若拿到明确不可售结果也按终止结果记录）。
- **衍生标签版本化**：`product_labels` 带 `taxonomy_version` 与 `method`；规则自动重算只覆盖未人工锁定的维度；`evidence_json` 保存命中的关键词/规则，便于在周度明细中解释。
- **schema 迁移**：版本存放在 `PRAGMA user_version`，`SCHEMA_VERSION=1`；迁移只可追加，旧程序遇到更高版本 DB 会拒绝运行；更新前若 schema 升级有数据库备份。

### 6.3 配置与保留策略

- 默认配置在 `config/`：`boards.yaml`（4 个榜单、节点、URL、页数/条数）、`settings.yaml`（刷新节奏、周度阈值、保留策略）、`taxonomy.yaml`（5 维 49 标签，version 1.0.0）、`update.json`（更新源）。
- 用户覆盖：`data/config/settings.yaml` 深合并；`data/config/taxonomy.yaml` 整体替代；`data/config/update.json` 覆盖更新配置；`data/config/boards.yaml` 当前仅保留、不加载（boards 只从根 `config/` 读取）。
- 数据目录默认 `data/`（可由 `RANKWATCH_DATA_DIR` 覆盖，具体见 `config.py`）；DB 使用 WAL 模式。
- 实际首轮数据量：DB 约 710 MB、自动备份约 710 MB、原始页占绝大部分；`.gitignore` 排除 `data/`、`.venv/`、`.runtime/`、`.update/`、发布包等。注意：当前本机已有一个 v0.3.0 安装的运行数据；发布包本身不含任何数据。

## 7. 周度分析与类型体系

### 7.1 时间与日状态

- 报告时区 `Asia/Shanghai`；自然周为周一 00:00 至周日 24:00。`refresh_runs.report_date` = 点击刷新时报告时区的日期；一轮即使跨午夜也整体归到该采集日。
- 某采集日多轮成功刷新只取**当天最后一个已发布轮次**的日状态；同日重复刷新只计 1 个采集日，不抬高 `appearances`。未被使用的同日轮次保留审计。
- 某日没有已发布轮次 → 缺失日；缺失日不算“不在榜”，不计入 `week_days/hist_days/prev_days`，不会被当成掉榜。
- 周度计算只读已发布快照；周度指标是**按需派生**（可在打开页面时计算，不落不可变周报；发布后结果随数据变化），没有后台周报任务。

### 7.2 状态与指标（`weekly.compute_week` 纯函数）

设自然周 `W`、榜单 `B`：`hist_days = [W_start−28d, W_start)`，`prev_days = [W_start−7d, W_start)`，有效日 = 该窗口内有已发布轮次的采集日。

- `history_ok = 存在有效日 且 最早有效日 ≤ W_start−28d 且 len(hist_days) ≥ 21`；`prev_week_ok = len(prev_days) ≥ 4`（配置项 `lookback_days/history_min_days/prev_week_min_days`）。
- 本周出现的 ASIN 按严格优先级归类：
  1. `limited_history`：`history_ok=False`（历史不足，页面不输出确定的新品/回榜结论）；
  2. `new`：`history_ok=True` 且不在 28 天历史日状态并集中（“本周新上榜”，不是“新上市”）；
  3. `reentry` / `unknown_transition`：历史出现过、上周未出现；`prev_week_ok=True` 为回榜，否则为未知转移；
  4. `continuing`：上周也出现。
- 指标：`rank_best`（周内最小名次）、`rank_latest`（周内最后一个在榜日的名次）、`rank_delta_best`（上周最佳名次 − 本周最佳名次，正数=上升；需上周覆盖达标）、`on_days`、`appearances = on_days / week_days`、`day_ranks`。另有双榜信号（同类目同时在热销榜与新品榜）。
- 页面默认展示**上一个完整自然周**；可选“本周进行中”并标注未定型。数据不足时显式显示“历史不足”，不会静默降门槛；手动刷新模式下首 3 周左右出现此状态属于正常保护。

### 7.3 类型分类

- 五个维度（互不替代）：**形态 form**（6 标签）、**材质 material**（14）、**风格 style**（10）、**功能 features**（11）、**尺寸 size**（8），共 49 个标签；配置在 `config/taxonomy.yaml`（taxonomy version `1.0.0`），无黑盒模型。
- 分类由英文标题的关键词/正则规则自动匹配，支持多个标签、主标签与置信度；当前实现 `method='rule'`。每条标签可带命中证据（关键词/规则），周度明细里可展开查看。
- 用户可在界面人工校正某 ASIN 的维度标签，人工结果 `method='manual'` 并锁定，不被后续自动重算覆盖；标题变化时只重算未锁定维度。分类不会反过来影响榜单排名或周度新品判定。
- 规则是启发式初版，允许 unknown/缺失；调整词表后按 `taxonomy_version` 重算；不将关键词命中当作绝对事实。

## 8. 看板页面

| 页面 | 说明 |
|---|---|
| 首页 · 刷新 | 最近发布时间、数据覆盖天数、竞品池/候选进度；「开始刷新（手动）」/「继续本轮」/「放弃并重新开始」；不运行时不发请求 |
| 周度新品 | 按周、榜单、状态筛选（新品 / 回榜 / 持续在榜 / 历史不足等），按 5 维类型筛选；展开明细看名次、证据；导出 CSV |
| 榜单明细 | 各榜各采集日的名次、价格、评分、评分数、优惠、商品页 BSR；可按类型筛选；数据只来自已发布轮次 |
| 候选项 | 最新完整榜单中发现、但不在竞品池的 ASIN；显示店铺/品牌画像；可手动加入竞品池（下一轮开始生效） |
| 竞品池 | 固定跟踪名单；加入/移出、备注；掉出 Top 100 后仍显示每轮商品页观察、价格/评分/BSR/库存/店铺趋势 |
| 类型分析 | 按 5 个维度查看榜单结构、新品分布与占比；可切换类目/榜单/周 |
| 数据与设置 | 数据路径、DB 大小、备份、schema 版本；软件更新面板（检查/下载/重启并更新/回滚）；清理中断轮次、续跑入口 |

界面实现：`src/rankwatch/app.py`（页面、筛选与交互）、`src/rankwatch/update_ui.py`（更新面板）、`src/rankwatch/queries.py`（只读查询与导出数据整形）、`src/rankwatch/weekly.py`（周度纯函数）。看板不调用更新器的私有实现访问网络：更新面板只调用 `bootstrap/updater.py` 的公开 API。

## 9. 工程结构、测试与发布

```text
shower-rank/
├─ start.bat / 启动.bat          # 入口：选 Python → bootstrap/launcher.py
├─ VERSION                       # 应用版本（当前 0.3.0）
├─ pyproject.toml / requirements.txt
├─ bootstrap/                    # 启动器、更新器、CLI、公钥（独立于业务包）
│  ├─ launcher.py                # 单实例 / 启动更新 / 健康检查 / 守护 / 回滚
│  ├─ updater.py                 # 清单验签、下载、暂存、事务应用、回滚
│  ├─ updater_cli.py             # status / check / stage / apply / rollback
│  ├─ VERSION                    # bootstrap 版本（0.3.0）
│  └─ keys/release-1.pem         # 更新验签公钥（可提交）
├─ config/                       # 随包默认配置（boards / settings / taxonomy / update）
├─ src/rankwatch/
│  ├─ app.py                     # Streamlit 7 页面
│  ├─ update_ui.py               # 软件更新面板
│  ├─ cli.py / worker.py         # 命令行与 Worker 启动
│  ├─ refresh.py                 # 刷新状态机（阶段、重试、发布）
│  ├─ sources.py / gate.py       # Fetcher 适配器、拦截识别、榜单门禁
│  ├─ parsers/                   # board.py / product.py / common.py
│  ├─ db.py / repository.py      # schema/迁移、领域读写
│  ├─ queries.py / weekly.py     # 只读查询、周度计算
│  ├─ taxonomy.py / maintenance.py
│  ├─ config.py / models.py / timeutil.py
├─ scripts/                      # 只在源码仓库：构建、更新冒烟、本地更新源、架构图
├─ tests/                        # pytest 套件 + fixtures（真实页面样本）
├─ docs/                         # 本文、UPDATE、IMPLEMENTATION、v0.2 底稿、assets
├─ data/                         # 本机数据（git 忽略；不进发布包）
├─ .runtime/ .venv/              # 运行时 / 虚拟环境（git 忽略；full 包含 .runtime）
└─ .update/                      # 更新器运行时状态（git 忽略）
```

- **依赖方向**：`app.py → queries.py / weekly.py / worker.py / update_ui.py`；`worker.py → cli.py → refresh.py → sources.py + parsers + gate.py + repository.py → db.py`；`bootstrap/*` 不 import `rankwatch`，保证更新组件独立于业务代码；`scripts/*` 为离线发布/演练工具；`weekly.py` 为纯函数，可独立测试。
- **测试**：2026-12-23 全量 `pytest` **884 项通过**。覆盖解析器（真实 HTML 夹具）、门禁、周度边界、仓库/迁移、查询、刷新服务（假 Fetcher 的端到端发布/续跑/失败路径）、CLI、Streamlit AppTest 冒烟；`scripts/update_smoke.py` 另做构建产物静态校验与真实更新端到端演练（验签、配置迁移、篡改拒绝、回滚）。测试不访问真实网络。
- **发布产物**：`release/shower-rank-v0.3.0.zip`（完整，含便携 runtime）、`release/shower-rank-v0.3.0-lite.zip`（轻量，自建 `.venv`）、`release/update/stable/`（`app-0.3.0.zip`、`runtime-win-py312.10-r1.zip`、`manifest.json`、`manifest.json.sig`）、`SHA256SUMS.txt`。完整/lite 包不包含 `data/`、`.venv/`、`.git/`、`scripts/`、`tests/`、`release-keys/`；私钥不入包。构建与发布步骤详见 [UPDATE.md](UPDATE.md)。
- **源码仓库**：`origin` 指向 GitHub `baddogxx/shower-rank`；main 分支。

## 10. 可靠性与已知限制

| 情形 | 系统行为 | 使用者该做什么 |
|---|---|---|
| Amazon 返回验证码/机器人页 | `BlockedError` 立即停止；榜单/竞品池硬目标失败则本轮不发布，候选阶段失败则提前结束候选并仍可发布；旧数据保持可读；不绕过验证 | 不要连续猛点刷新；等待网络被 Amazon 放行，或换用已获授权的数据源/API 适配器 |
| 刷新中途关窗口/进程被杀 | 轮次标为 `interrupted`；已保存原始页与目标状态保留 | 重新打开首页点「继续本轮」，只补未完成项 |
| 某个榜单缺条/乱序/重复 | 门禁拒绝该榜单快照，本轮失败；不进入第二阶段；缺数据绝不冒充排名下降 | 续跑该轮；若页面结构变化需更新 parser |
| 某个候选商品页失败 | 候选画像软失败，不阻塞发布；显示待补全 | 无需处理；下一轮自动重试 |
| 某竞品商品页失败 | 硬目标失败，本轮不发布；保留旧数据 | 修复网络/拦截后继续本轮；只补失败竞品 |
| 长时间没点刷新 | 缺失日不计入有效采集日，不被当作掉榜；页面显式显示覆盖不足/历史不足 | 持续积累；至少 21 个有效历史日后才有可靠周度新品结论 |
| 更新清单签名/哈希/结构非法 | 验签或校验失败立即中止，不下载/不改文件；`last_error` 记录原因 | 查看 `updater_cli.py status --json`、`.update/state.json`；不要绕过校验 |
| 新版本预检或启动失败 | 自动回滚上一版（最近一次快照）；旧数据保留 | 查 `.update/launcher.log`；必要时用 CLI `rollback` 或恢复完整包 |
| 旧程序打开更高 schema DB | 程序拒绝打开并报错，避免写坏数据 | 安装支持新 schema 的新版完整包，或恢复更新前备份 |
| 当前版本的系统性限制 | 仅 Windows x64；手动刷新；Amazon 美国站；更新无增量/无自动降级；bootstrap 不自动更新；快照仅最近一次；`config/update.json` 为受管文件；`data/config/boards.yaml` 暂不加载；关键词分类为启发式 | 见 README「已知限制」与 UPDATE 第 14 节 |

## 11. 扩展点与演进建议

- **更换数据源**：实现 `sources.Fetcher` 协议（或在 `sources.py` 增加新适配器），保留原始页/解析/门禁/发布语义；周度、分类、UI 无需改动。这是应对 Amazon 反爬的最重要扩展点。
- **新增榜单或类目**：在 `config/boards.yaml` 添加条目（含 `expected_pages=2`、`expected_items=100` 等）；门禁与目标生成自动适配。若 Amazon 改版为不同页数/条目数，需同步调整门禁与解析器。
- **周度阈值**：`config/settings.yaml` 的 `weekly.lookback_days/history_min_days/prev_week_min_days` 可调；降门槛会被页面如实展示，不会隐藏覆盖情况。
- **分类体系**：更新 `config/taxonomy.yaml` 并提升 `version`；`maintenance reclassify` 可重算；人工锁定不受影响。后续可加 LLM 辅助或人工复核队列，但应保留证据和版本。
- **在线更新**：修改 `bootstrap/`（启动器/更新器/公钥）必须发布新的完整包，`min_bootstrap` 用来提示旧客户端；运行时依赖变化需升级 `runtime.json.id` 并重新构建 runtime zip；未来如接多镜像、增量更新、代码签名，可在保持清单校验与事务语义的前提下扩展。
- **若将来做团队/云端版**：需要在当前本地数据层之上增加身份认证、多租户隔离、服务器端抓取与审计；这超出当前“面向个人的本地分发版”范围，不应与当前架构混用。

## 12. 相关文档

- [README.md](../README.md)：简介、快速启动、页面、数据口径、更新与常见问题。
- [使用说明.txt](../使用说明.txt)：解压即用的用户手册（随发布包分发）。
- [UPDATE.md](UPDATE.md)：更新协议、清单字段、构建发布、托管、回滚与演练。
- [IMPLEMENTATION.md](IMPLEMENTATION.md)：v0.2 实现与真实网络验收记录（历史记录；v0.3.0 的更新验证见其补充说明与 UPDATE）。
- [amazon-shower-curtain-rank-monitor-architecture.md](amazon-shower-curtain-rank-monitor-architecture.md)：v0.2 需求调研与周度/分类设计底稿。
- 架构图源文件：`scripts/render_architecture.py`（可重绘）；图片：`docs/assets/architecture-overview.png`。
