# Shower Rank · 浴帘榜单研究台

本地运行、面向个人用户（每份安装的数据互相独立）、**手动刷新**的亚马逊美国站浴帘榜单监测与周度新品分析工具；v0.3.0 起支持**面向分发的在线签名更新**。

覆盖 4 个榜单（每榜 Top 100）：

| 类目 | 热销榜 | 新品榜 |
|---|---|---|
| 浴帘套装（节点 13159327011） | Best Sellers | New Releases |
| 浴帘（节点 13749881） | Best Sellers | New Releases |

> 当前架构、进程模型、数据流与在线更新设计见 [系统架构（v0.3.0）](docs/ARCHITECTURE.md)（含架构总览图）。
> 在线更新、签名与发布托管步骤见 [在线更新与发布指南](docs/UPDATE.md)；v0.2 实现验收历史见 [实现说明](docs/IMPLEMENTATION.md)；v0.2 需求与周度/分类设计底稿见 [架构设计定稿（v0.2）](docs/amazon-shower-curtain-rank-monitor-architecture.md)。

![Shower Rank v0.3.0 系统架构总览](docs/assets/architecture-overview.png)

## 一键启动

在项目目录双击 **`start.bat`**（或 `启动.bat`）。完整步骤与常见问题也写在 [使用说明.txt](使用说明.txt) 里，解压后可直接发给使用者。

- `start.bat` 由启动器 `bootstrap/launcher.py` 托管：单实例、启动前自动应用已下载更新、健康检查、新版本起不来自动回滚。
- **完整发布包**：内置便携 Python 3.12 运行时和全部依赖（`.runtime/`），解压后**无需另装 Python**，通常几秒内启动；请不要删除 `.runtime/`。
- **源码仓库 / lite 包**：不含 `.runtime/`，首次启动会自动创建 `.venv` 并安装依赖（需要 Windows 10/11、Python 3.11+ 与网络，通常 1–3 分钟）。依赖优先使用清华 PyPI 镜像，失败自动回退官方源；如需自定义镜像，可先设置 `RANKWATCH_PIP_INDEX` 环境变量。
- 启动后默认自动打开浏览器 `http://127.0.0.1:8501`；若没有自动打开，手动访问该地址即可。
- 本工具**没有后台定时器**：只有你在「首页 · 刷新」点击 **开始刷新** 才会访问 Amazon。旧数据始终保留；刷新期间旧数据仍可查看。
- 可选：`set RANKWATCH_PORT=8502` 后启动可换端口；`start.bat --no-browser` 不自动弹浏览器；`start.bat --no-update` 启动时不检查/套用更新；`start.bat --check-only` 只输出一次更新检查 JSON 后退出。
- 在线更新默认关闭：只有 `config/update.json` 的 `manifest_url` 配置了更新源（或设置了环境变量 `RANKWATCH_UPDATE_URL`）才会联网检查。

首次打开后：进入「首页 · 刷新」→ 点击「开始刷新」。第一次完整轮次只有 1 天数据，周度页会如实显示「历史不足」，不会把首周所有商品都标成新品。

> 首次刷新时竞品池为空，4 个榜共约 400 个候选 ASIN 需要逐个抓取商品页补店铺画像，候选阶段可能需要 15–25 分钟；首页会显示 `ok N/404` 的进度。此后若不再每周新增大量候选，刷新会明显更快。**刷新期间不要关闭黑色命令行窗口。**

## 页面能做什么

| 页面 | 作用 |
|---|---|
| 首页 · 刷新 | 查看上次发布时间、数据覆盖天数；手动开始/继续刷新；看进度与失败原因 |
| 周度新品 | 按周、榜、状态（新品/回榜/持续在榜/历史不足）筛选；按「浴帘类型」多维筛选；导出 CSV |
| 榜单明细 | 每个榜、每一天的名次、价格、评分、评分数、优惠、商品页 BSR；按类型筛选 |
| 候选项 | 从最新完整榜单中发现但不在竞品池的 ASIN；显示店铺/品牌（若商品页获取成功）；手动加入竞品池 |
| 竞品池 | 固定跟踪名单；**掉出 Top 100 后仍继续抓取商品页指标**；查看每个 ASIN 的趋势 |
| 类型分析 | 5 个维度（形态/材质/风格/功能/尺寸）下的榜单结构与新品分布 |
| 数据与设置 | 查看路径、数据库大小、备份、schema 版本；软件更新（检查/下载/重启）；清理中断轮次/续跑入口 |

类型分类是**可解释的关键词规则**（`config/taxonomy.yaml`，49 个标签，支持人工覆盖），不是黑盒模型；在「周度新品」展开 **查看某条周度明细** 可看到标签详情与命中的标题词，词表后续可逐步调整。

## 配置

默认配置在 `config/`：

| 文件 | 作用 |
|---|---|
| `boards.yaml` | 4 个榜单的 ID、类目节点、页面 URL、期望页数与条数（每榜 2 页 × 50 条） |
| `settings.yaml` | 刷新节奏/重试/超时、周度门槛、原始页与备份保留策略 |
| `taxonomy.yaml` | 5 维 49 个类型标签与关键词规则 |
| `update.json` | 在线更新源地址 `manifest_url`、频道 `channel`、启动时是否自动检查 `auto_check` |

- **用户覆盖**：`data/config/settings.yaml` 深合并；`data/config/taxonomy.yaml` 整体替代；`data/config/update.json` 覆盖更新配置。`data/config/boards.yaml` 目前只保留、不加载，修改榜单请改根 `config/boards.yaml`。
- **环境变量**：`RANKWATCH_HOME`（安装根）、`RANKWATCH_DATA_DIR`（数据目录，默认 `data/`）、`RANKWATCH_PORT`（看板端口，默认 8501）、`RANKWATCH_UPDATE_URL`（临时更新源，仅覆盖 `manifest_url`）、`RANKWATCH_PIP_INDEX`（lite/源码包安装依赖的 PyPI 镜像）。
- **更新源配置的优先级**（低 → 高）：随包 `config/update.json` → 用户 `data/config/update.json` → `RANKWATCH_UPDATE_URL`。`config/update.json` 是受管文件，升级时会被新版本替换；需要长期保留的地址请放 `data/config/update.json`。

## 数据与口径

- 所有数据都在本机 `data/`：SQLite `data/rankwatch.db`、原始 HTML、日志 `data/logs/`、备份 `data/backups/`、导出 `data/exports/`。不会上传到任何地方。
- 一次真实完整运行后 `data/` 约 1.42GB（SQLite 约 710MB + 自动备份约 710MB，数据库内原始商品页 HTML 占绝大部分）；`data/` 与 `.venv/` 都不纳入 git，也不会打进分享压缩包。
- 同一自然日（`Asia/Shanghai`）重复点击刷新只计为 1 个采集日；漏刷的天不会被当成「掉榜」。
- 周度新品需要至少 **21 个有效历史采集日**（回看 28 天）才给出「新品/回榜」结论；不足时显示「历史不足」。这是手动刷新模式下对数据质量的诚实保护。
- 一轮刷新只有在 **4 个榜全部成功 + 所有竞品全部成功** 后才整体发布；任何硬目标失败都不发布，旧快照保持可读，可修复后继续该轮。
- 候选商品页失败是软失败：只影响候选项店铺画像，不阻塞榜单发布。
- 竞品池固定在轮次开始时；轮次进行中加池的竞品从下一轮开始跟踪。

## 在线更新（v0.3.0+）

更新器代码在 `bootstrap/`，独立于看板代码；所有更新都经过签名清单校验，不会裸下载覆盖。发布者完整步骤见 [docs/UPDATE.md](docs/UPDATE.md)（构建/发布脚本只在源码仓库中，不在发布包内）。

> **当前启用状态**：本仓库和 v0.3.0 发布包中的 `config/update.json` 默认 `manifest_url` 为空，**开箱不会检查更新**。要让分发出去的软件能在线更新，需要发布者先把 `release/update/stable/` 托管到 HTTPS 静态空间，再配置更新源地址（推荐写使用者侧的 `data/config/update.json`，或构建前写入 `config/update.json`）。本项目不包含公网托管服务；本地可用 `scripts/update_server.py` 演练。**完整包和轻量包都必须各自配置可访问的更新源；配置只影响“检查更新”，不影响软件正常运行。**

**使用者侧**

1. 配置了更新源的版本，启动时 `start.bat` 会自动检查；纯程序更新会自动下载、验签、切换并做启动健康检查，无需手动解压。
2. 也可以在看板「数据与设置 → 软件更新」中手动「检查更新 → 下载更新 → 重启并更新」。重启按钮要求页面由 `start.bat` 启动，且当前没有刷新 worker 在跑；如果正在刷新，等刷新结束或关闭后重新运行 `start.bat`，启动器会应用已下载的更新。
3. 需要新便携运行时（`runtime.id` 变化）或跨版本要求的更新，不会被启动器静默替换；界面会给出提示，请使用新版完整包。用户数据 `data/` 永远不被替换；用户修改过的 `config/` 文件会自动保留到 `data/config/` 并在之后优先加载。
4. 若新版本启动失败，启动器自动回滚到旧版本；也可以用 `bootstrap/updater_cli.py status --json` 查看状态与回滚信息。

**发布者侧**

- `scripts/build_release.py build` 产出完整包、轻量包与 `release/update/stable/`；把该目录上传到任意 HTTPS 静态空间，将 `stable/manifest.json` 的公开 URL 填入 `config/update.json` 的 `manifest_url` 后重新构建，或让使用者设置 `RANKWATCH_UPDATE_URL`。
- 更新源只是静态文件目录，本项目不包含服务器托管；本地验收可用 `scripts/update_server.py`，正式分发请用 HTTPS。
- 私钥默认在仓库外 `release-keys/release-1.key`，绝不提交/打包；公钥在 `bootstrap/keys/release-1.pem`。丢失私钥将无法再发布被现有客户端信任的更新。

## 命令行（开发/排障）

```powershell
$env:PYTHONPATH = "src"
.venv\Scripts\python.exe -m rankwatch.cli init-db
.venv\Scripts\python.exe -m rankwatch.cli refresh          # 自动续跑未完成轮，否则开新轮
.venv\Scripts\python.exe -m rankwatch.cli refresh --new    # 强制开新轮
.venv\Scripts\python.exe -m rankwatch.cli status
.venv\Scripts\python.exe -m rankwatch.cli export-week --week 2026-12-14
.venv\Scripts\python.exe -m rankwatch.cli pool add B0GZ497B7Q --note "竞品A"
.venv\Scripts\python.exe -m rankwatch.cli backup
.venv\Scripts\python.exe -m rankwatch.cli reclassify --if-version-changed --json
.venv\Scripts\python.exe bootstrap\updater_cli.py status --json
.venv\Scripts\python.exe bootstrap\updater_cli.py check --json
```

测试：

```powershell
.venv\Scripts\python.exe -m pytest
```

## 发布包（发给别人用）

`release/` 目录下提供两种 v0.3.0 压缩包，均不包含 `data/` 数据、备份、日志、发布脚本与测试：

- **`shower-rank-v0.3.0.zip`（完整包，推荐）**：内置 Windows x64 便携 Python 3.12.10 运行时与全部依赖（约 109 MB）；对方解压到本地文件夹后双击 `start.bat` 即可，**无需安装 Python、无需联网装依赖**。请保留 `.runtime/` 文件夹，不要删除；不要直接在压缩包预览窗口里运行。详见包内 [使用说明.txt](使用说明.txt)。
- **`shower-rank-v0.3.0-lite.zip`（轻量包）**：只有运行所需源码、配置、更新组件和文档（约 0.21 MB）；对方需要自备 Python 3.11+，首次启动会自动联网安装依赖。
- **`release/update/stable/`**：更新源静态目录，含 `app-0.3.0.zip`、`runtime-win-py312.10-r1.zip`、`manifest.json` 与 `manifest.json.sig`；不要把它和完整包混为一谈。

发布包由 `main` 分支标签 `v0.3.0` 构建，不纳入 Git 历史。系统架构与数据模型见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)；更新协议与发布步骤见 [docs/UPDATE.md](docs/UPDATE.md)；v0.2 时期的真实网络验收记录见 [实现说明](docs/IMPLEMENTATION.md)。

## ⚠️ 已知限制（请先看）

**Amazon 反爬是采集稳定性的主要外部不确定性；工具不会绕过验证码。** 实测记录：

- **2026-12-18 探测**：单个榜单页首次请求成功（HTTP 200，492 KB，完整解析 50 条）；紧接着请求商品详情页时被跳转到 `Click the button below to continue shopping` 的验证页（约 3.8 KB），随后榜单也返回同一拦截页。
- **2026-12-21 真实轮次 #2**：4 个榜单全部成功并整体发布（**4 个快照、400 条榜单名次**）；候选商品页 357 个成功、2 个 ASIN 不匹配、1 个遇到验证页后程序停止后续候选，跳过剩余 40 个候选。候选商品页是软目标，不影响榜单发布。本轮从开始到发布约 23 分钟，最终状态 `published`。
- **结论**：完整榜单刷新已经实际跑通；但商品页（竞品/候选项）更容易触发验证。工具识别到验证页会**立即停止、不重试**，不会把失败伪装成空数据；硬目标（4 个榜单、竞品池成员）失败时整轮不发布、旧数据保持可读；候选阶段遇到验证页则提前结束并仍发布已完成榜单。需要稳定数据时，应使用你有权访问的官方 API 或合规数据源替换 `Fetcher`（`sources.py`），核心数据/周度逻辑无需改动。详见 [实现说明](docs/IMPLEMENTATION.md)。

其他范围说明：

- 只配置了 Amazon 美国站；暂不做登录、代理池、验证码破解、自动定时、团队权限或消息通知（均非当前个人单机版范围）。
- 真实数据尚未积累 21 天，因此「新品/回榜」的周度结论目前只在夹具上验证过；首次真实使用的前 3 周会显示「历史不足」。
- 类型标签是关键词规则初版，后续可根据你实际关注的关键词继续调整 `config/taxonomy.yaml`。

## 常见问题

### 提示“上一轮未完成 / 进程中断”怎么办

- 2026-12-21 已修复 Windows venv 启动器 PID 被误判为“已有刷新进程”的问题（见 [实现说明](docs/IMPLEMENTATION.md) 第 6 节）；修复后点「继续本轮」即可从已完成的目标续跑，不必从头重抓。
- 如果进程确实被中断（例如关掉命令行窗口、电脑休眠），当前轮次会显示“进程中断，本轮可继续”；重新打开页面点「继续本轮」即可。
- 若持续失败，先看首页显示的失败原因或 `data/logs/refresh-run-N.log`：若是 Amazon 验证页，请参考上面的真实网络限制，不要反复狂点刷新。

### 从压缩包首次启动要注意什么

- 解压后双击 `start.bat`（或先看包内 `使用说明.txt`）。完整包已内置运行时，通常几秒内启动；lite/源码包首次启动需要联网安装依赖，可能要等 1–3 分钟。
- 压缩包不含 `.venv/` 和 `data/`，所以第一个打开的人看到的是空库，需要从零开始手动刷新、逐日积累历史。

### 在线更新检查失败 / 新版本启动失败怎么办

- 先确认 `config/update.json` 的 `manifest_url` 可被本机访问（正式环境必须 HTTPS；本地验收可用 `http://127.0.0.1` 或 `http://localhost`），并检查 `bootstrap/updater_cli.py status --json` 的 `last_error` 与 `.update/state.json`。
- 新版本启动健康检查失败会自动回滚，旧版本继续服务；查看 `.update/launcher.log` 与 `last_apply`。若自动回滚也失败，可按 [docs/UPDATE.md](docs/UPDATE.md) 的手动恢复步骤处理（`data/` 不会被更新过程删除）。
- 更新不会在刷新 worker 运行时执行；如在页面点了「重启并更新」但没反应，检查是否从 `start.bat` 启动、是否仍有刷新任务在跑，或关闭后重新双击 `start.bat`。
