# 亚马逊浴帘榜单监测与周度新品分析：架构与设计定稿

> 版本：v0.2（设计底稿）· 2026-12-18

> **当前实现（v0.3.0）的系统架构见 [ARCHITECTURE.md](ARCHITECTURE.md)**；在线更新见 [UPDATE.md](UPDATE.md)；v0.2 验收历史见 [IMPLEMENTATION.md](IMPLEMENTATION.md)。

> 适用：个人本机 · amazon.com（US）· Shower Curtains / Shower Curtain Sets · Best Sellers + New Releases

> 状态：本文件保留 v0.2 时期的需求调研、周度口径推导与分类设计，作为历史设计底稿；与当前实现或 [ARCHITECTURE.md](ARCHITECTURE.md) 不一致处，以后者为准。
> 本版取代 v0.1 草案（v0.1 草案原稿不在本发布包内）。代码见项目根 `src/rankwatch/`。

---

## 0. 一页结论

**推荐形态：一个装在你本机、双击启动、浏览器打开的本地小应用。唯一主操作是点〔刷新数据〕。**

```text
点击〔刷新数据〕
  → 创建一轮 refresh_run（采集日 = 点击当天，Asia/Shanghai）
     ① 4 个榜单 × 2 页：抓取 → 解析 → 完整性门禁 → 本轮榜单快照
     ② 候选项店铺画像：首轮/新出现候选补店铺、品牌（约 400 个 → 以后增量）
     ③ 竞品池全员：逐个抓商品页，拿到本轮价格、评分、BSR、库存、两家店铺
  → 核心目标全部成功（4 榜 + 竞品池全员）
  → 整轮发布：页面统一切到本轮数据；之前一直显示上一轮完整数据
```

默认技术栈：**Python 3.12 + httpx/lxml + Pydantic v2 + SQLite + Streamlit 本地页面 + 独立后台刷新进程**；原始 HTML 压缩落盘。没有定时任务、没有云主机、没有登录/权限、没有消息推送、没有微服务。

### 0.1 已确认口径

| 项目 | 已确认口径 |
|---|---|
| 使用场景 | 个人使用，单用户；不考虑团队、登录、角色、权限 |
| 软件形态 | 本机运行、浏览器打开的小应用；操作尽量傻瓜 |
| 刷新触发 | 用户在页面手动点按钮；没有定时刷新 |
| 刷新量级 | 用户约一天点一次；接受等待，但必须显示进度条 |
| 刷新目标 | 每次点击后：4 榜更新；候选项补店铺；**竞品池所有竞品都必须更新到本轮最新** |
| 完成方式 | 4 榜 + 竞品池全员都成功才算完成；不发布半成品；失败列出、可重试 |
| 候选项 | 榜单自动发现候选项，**不自动入池**；用户手动逐条/批量加入 |
| 竞品池（你说的候选池） | 用户手动加入的长期跟踪名单；掉出 Top 100 也继续跟踪；只有手动移出才停 |
| 候选店铺 | 选 B：候选项也补店铺、可筛选；首轮把 4 榜候选也补商品页；以后新候选增量补 |
| 店铺口径 | 同时采集卖家店铺（Sold by）和品牌店铺（Visit the Store）；默认按**卖家店铺**分组，可切品牌店铺；未知归“店铺未知” |
| 竞品指标 | 价格、优惠标记、评分、评分数、商品页 BSR、可售/库存状态、两家店铺；满足目的 |
| 每周新品 | 按采集日统计；同一天多次刷新只取当天最后一次；缺刷不算掉榜；覆盖不足标“数据不足”；前 28 天不硬判新品 |
| 类型分类 | 多维标签（形态、材质/工艺、风格/主题、功能特性、尺寸），规则优先，可选 LLM，人工可改 |

### 0.2 与 v0.1 的关键变化

- **删掉**：定时调度、APScheduler/系统计划任务、云主机+PostgreSQL 默认、多人协作/权限/登录、邮件/飞书/企微告警、增量补全竞品方案。
- **新增**：候选 → 手动入池的流程、竞品池长期跟踪、按商品页店铺分组、整轮发布状态机、进度条/重试、按采集日去重的周度算法、候选画像（B）。
- **保留**：四榜实测结论、快照/门禁/周度状态机、分类体系、可切换 Fetcher、合规与测试思路。

---

## 1. 榜单、需求与边界

### 1.1 四个榜单

四个链接实际是 **2 个类目 × 2 种榜单 = 4 个 board**：

| 类目节点 | 类目名（实测标题） | 榜单 | 规范化地址 |
|---|---|---|---|
| `13159327011` | Shower Curtain Sets | New Releases | `https://www.amazon.com/gp/new-releases/home-garden/13159327011/` |
| `13749881` | Shower Curtains | New Releases | `https://www.amazon.com/gp/new-releases/home-garden/13749881/` |
| `13159327011` | Shower Curtain Sets | Best Sellers | `https://www.amazon.com/gp/bestsellers/home-garden/13159327011/` |
| `13749881` | Shower Curtains | Best Sellers | `https://www.amazon.com/gp/bestsellers/home-garden/13749881/` |

URL 中的 `ref=...`、追踪参数不参与业务键；只存 `marketplace + node_id + board_type` 和规范化 URL。每榜取 Top 100：页面初始只渲染 30 张卡片，但每页内嵌 50 条名次记录，两页覆盖。

### 1.2 术语

| 术语 | 含义 |
|---|---|
| 候选项 | 从最新榜单里发现、尚未加入竞品池的 ASIN；只展示，不自动跟踪 |
| 竞品池 | 用户手动加入的长期跟踪名单（你之前说的“候选池”）；是后续每轮全量探针的对象 |
| 一轮刷新 / refresh_run | 用户点一次〔刷新数据〕触发的一整套工作；成功时一次性发布 |
| 采集日 / report_date | 点击刷新那一刻的 `Asia/Shanghai` 日期；整轮数据归到同一个采集日 |
| 有效采集日 | 某榜单在某采集日至少有一轮已发布快照；周度算法只按有效采集日计算 |
| 卖家店铺 | 商品页 `Sold by` 链接对应的卖家（样例为 `merchantID`） |
| 品牌店铺 | 商品页 `Visit the ... Store` 链接对应的品牌店（样例来自 `bylineInfo`） |

### 1.3 做与不做

**做：**

- 四个固定榜单的 Top 100 快照、周度新品/回榜/排名变化、类型筛选、店铺分组、候选项/竞品池、CSV/Excel 导出。
- 一旦未来要加榜，只加配置，不改周度、分类、UI 主逻辑。

**不做（第一版）：**

- 销量/销售额估算、利润估算、评论情感分析、广告分析。
- 团队账号、云端常驻、自动日报推送、手机 App。
- 跨市场（UK/DE 等）；跨类目自由扩展（配置能力保留，但不做界面）。
- 自动把候选加入竞品池；自动定时抓取；自动在后台补竞品详情。

**口径边界：**

- “每周新品”指**本周新进入榜单观察范围**（new to board），不是“刚上市”。界面称“新上榜 / 新品榜新面孔”，不称“首发”。
- 手动刷新意味着你缺刷的日子没有数据；系统必须显示有效采集日，缺刷不是“掉榜”。
- “最新数据”指**最近一次已发布本轮完整数据**；不是每一条记录各自的最新时间拼在一起。
- 榜单名次是 Amazon 在固定采集上下文下的一次展示结果，不等于销量排名；商品页 BSR 也不是榜单名次，两者分开存、分开展示。

---

## 2. 数据源实测结论（2026-12-18）

以下是对 4 个榜单和 1 个商品页做低频率实测得到的事实，直接决定了架构。原始页面副本保存在 `tests/fixtures/`（8 个榜单页 + 1 个商品页）。

| 观察 | 实测证据 | 对设计的要求 |
|---|---|---|
| 4 榜都能拿完整 Top 100 | 每榜第 1 + 第 2 页；每榜 100 个唯一 ASIN、名次连续 1–100 | 每榜固定抓两页；门禁必须校验连续名次 |
| HTML 初始只渲染 30 张卡片，但内嵌 50 条名次记录 | `data-client-recs-list` 含 50 个 ASIN 与 `render.zg.rank`；每页只有 30 个完整卡片 | 名次从内嵌 JSON 解析；卡片只作丰富字段；只解析 DOM 会漏约 40% |
| 2 页覆盖 100 名 | 第 1 页 1–50，第 2 页 51–100 | 两页都成功才能发布；契约测试兜底 |
| 卡片上的价格、评分可能为空 | 首屏 30 张卡片中价格约 19–25 张、评分 23–30 张有值（各榜不同） | 价格/评分/评论数可空，不参与完整性硬门禁；记录字段覆盖率 |
| 地区/货币会影响展示 | 未设偏好时显示 Delivers to China + CNY；设 `i18n-prefs=USD; lc-main=en_US` 后为 USD | 固定上下文并记录；价格存最小货币单位 + 币种，不混币比较 |
| 商品页没有可靠的“上市日期” | 抽检 `B0GZ497B7Q` 无 `Date First Available`，但有 BSR | 用 `first_seen_at` 和 New Releases 做时间依据；上市日期只可做可选补充 |
| 跨榜有少量重复 | 当次唯一跨榜重复是 `B0GZ497B7Q`（New Releases-Sets #1 与 Best Sellers-Sets #51）；四榜 400 条 → 399 个唯一 ASIN | 每个榜独立存名次；商品按 ASIN 关联；候选项按 ASIN 去重显示来源榜 |
| New Releases 季节/主题性强 | 当次前 30 大量为圣诞/冬季主题；也有定制照片、蕾丝、荷叶边 | 风格维度含节日/季节并支持多标签；周报按类型拆开看 |
| 商品页才有店铺、BSR、库存、优惠 | 样例：`Sold by` → Dynamene（`merchantID` = A12KZCWMTLXBTR，链接含 seller 参数）；品牌店 → `Visit the Dynamene Store`，路径 `/stores/Dynamene/page/BECF0F5E-1F33-4ED1-A026-31F6DEBCAEB2` | 店铺分卖家店和品牌店两个角色，都存但不混为一个；必须抓商品页 |
| 商品页比榜单页大 | 样例 `dp-B0GZ497B7Q.html` 约 2.24 MB；榜单页约 0.44 MB/页 | 竞品池约 400 个时每天约 0.9 GB 原始商品页；商品页原档必须短期保留，不能无限留 |
| 当前低频 HTTP 可取到页面，但不是长期保证 | 本次 8 次列表请求 + 1 次商品页请求成功，未见验证码；仅代表当时、低频率 | Fetcher 可替换、可降级；保留原始页；正式运行前核对授权条款 |

> 实测只代表当次快照，不把任何 ASIN/名次写死到代码或规则里。

---

## 3. 总体架构

### 3.1 设计原则

1. **一个入口、一个主按钮**：用户只需点〔刷新数据〕；没有隐藏的定时任务、后台轮询或自动入池。
2. **先归档，再解析**：原始 HTML 先落盘并记 hash/时间/状态，再解析；parser 改动可重放历史。
3. **快照不可变**：榜单快照与商品观察只追加、不覆盖；修正通过重跑/新派生版本完成。
4. **按轮发布**：4 榜 + 竞品池全员都成功才发布新一轮；运行期间页面继续展示上一轮完整数据，避免半新半旧。
5. **候选与竞品池分离**：榜单自动发现候选项，用户手动加入竞品池；只有竞品池被全量跟踪；周度分析针对全部榜单，不受竞品池选择影响。
6. **店铺是观察属性**：每轮商品观察分别记录卖家店/品牌店；默认按卖家店展示，可切品牌店；不把店铺写死成商品永久属性。
7. **派生可重算**：周度指标、分类标签都是派生数据；带版本号、可重算；人工确认锁定不被覆盖。
8. **适配器隔离**：取数（直接 HTTP / 浏览器 / 持牌数据服务）与业务逻辑解耦；更换来源不影响周度和分类。
9. **克制与合规**：低频、低并发、看重试与停止；不绕过验证码、不做高频轮换、不伪造身份。

### 3.2 组件图

```mermaid
flowchart TB
  UI["本地看板（Streamlit）<br/>刷新按钮 · 进度条 · 候选项 · 竞品池 · 周度 · 导出"] -->|启动/轮询| JOB["刷新 Worker（独立子进程）<br/>refresh_run 状态机"]
  CFG["config/boards.yaml<br/>+ settings.yaml"] --> JOB
  JOB --> BF["榜单 Fetcher + Board Parser"]
  JOB --> PF["商品页 Fetcher + Product Parser"]
  BF --> RAW[("data/raw<br/>榜单页 gzip 全留 / 商品页短期")]
  PF --> RAW
  BF --> GATE["榜单完整性门禁"]
  GATE --> DB[("SQLite<br/>data/rankwatch.db")]
  PF --> DB
  DB --> WEEK["周度引擎（按采集日去重）"]
  DB --> CLS["分类服务（规则 → 可选 LLM → 人工）"]
  DB --> POOL["竞品池 / 店铺视图"]
  WEEK --> UI
  CLS --> UI
  POOL --> UI
  UI --> EXP["CSV / Excel"]
```

数据库既是业务库，也是 Worker 和 UI 之间的进度通道：Worker 把每轮目标和状态写入 SQLite，UI 每秒轮询，不把长时间任务绑在页面回调里。

### 3.3 组件职责

| 组件 | 职责 | 关键约束 |
|---|---|---|
| 启动器 + UI | 双击启动、自动开浏览器；页面展示、按钮、筛选、导出、人工复核 | 只绑定本机；不直接发请求、不算周度规则 |
| 刷新 Worker | 创建/续跑 `refresh_run`；执行榜单、候选画像、竞品探针；重试；发布 | 单实例锁；同一时刻只允许一轮；所有进度写 DB；独立子进程 |
| 榜单 Fetcher + Parser | 抓 4 榜各 2 页；解析内嵌名次 + 卡片字段；输出 Parser 结果 | 不带业务状态；保存原始页；解析器有版本号 |
| 榜单门禁 | 两页成功、50 条/页、100 个连续唯一名次；校验失败拒绝快照 | 失败/被拦截不等同掉榜；字段缺失不拒绝 |
| 商品 Fetcher + Product Parser | 抓候选/竞品商品页；解析店铺、价格、优惠标记、评分、评分数、BSR、可售状态 | 校验 ASIN 与请求一致；店铺同时取卖家店/品牌店；缺失就空，不猜 |
| 候选/画像服务 | 候选项去重、补店铺画像；维护 `product_profiles` | 画像失败只标待补全，不阻塞核心发布 |
| 竞品池服务 | 手动加入/移出；每轮给出必抓清单；当前按店铺分组视图 | 不自动入池、不自动移出；掉榜继续抓 |
| 周度引擎 | 按采集日取日状态，算 new/reentry/rank 变化/覆盖等 | 只读已发布数据；不把缺刷日当作不在榜 |
| 分类服务 | 规则 → 低置信 LLM → 人工复核；多维标签 | 只对首次/文本变化商品做；允许 unknown；人工锁定 |
| 导出 | 当前筛选结果导出 CSV/Excel | 带上筛选条件、数据截至时间、评分/价格缺失说明 |
| 本地存储 | SQLite WAL + 原始文件 + 自动备份 | 结构化长期保存；商品页原档短期保存 |

### 3.4 一次〔刷新数据〕的完整流程

#### 触发与准备

- 页面只允许一个活跃 refresh_run。若正在运行，〔刷新数据〕按钮禁用，竞品池的加入/移出操作也锁定。
- 点击后：创建 `refresh_runs` 行，`report_date` = 点击时的 Asia/Shanghai 日期，`status = running`；启动独立 Worker 子进程；UI 轮询进度。
- 刷新期间：页面顶部显示进度条和“当前页面仍是上一次完整数据（YYYY-MM-DD HH:mm）”提示；所有分析页仍读已发布数据。
- 如果上一轮失败未完成：主按钮变为〔继续本轮（重试失败项）〕，同时提供〔放弃本轮并重新开始〕；重试只重抓失败/未完成目标，不重复已完成目标。
- 如果上一轮被中断（应用关闭/断电）：下次启动标 `interrupted`，已保存的原始页和目标状态保留，可继续或放弃。

#### Stage 1：四个榜单

1. 按顺序抓每个榜单的第 1、2 页；每页响应先保存原始文件（gzip + hash + HTTP 状态 + 抓取时间 + 固定上下文），记录到 `raw_pages`。
2. 解析 `data-client-recs-list` 得 50 条 ASIN + 名次；解析卡片得标题/价格/评分/评论数/图片（可为空）。
3. 合并两页并过门禁：4 个榜单都要 100 个唯一 ASIN、名次恰为 1..100。
4. 每榜在内部自动重试（指数退避 + 抖动，例如最多 2 次）；仍失败，记录 `refresh_targets(kind='board', status='failed')`，继续处理其余榜单。
5. 全部尝试完后，若任意榜单失败：本轮标 `failed`，不启动 Stage 2；已成功的榜单结果保留在本轮，等待〔继续本轮〕时只补失败榜单。

**通过门禁的榜单快照先写入本轮 staging 数据，但 UI 不展示，直到整轮发布。**

#### Stage 2：竞品池 + 候选画像（按 ASIN 去重）

在 Stage 1 全部成功后才计算目标——因为候选项来自这一轮的 4 个榜单。目标分两类：

| 目标 | 来源 | 是否阻塞发布 |
|---|---|---|
| `pool_asin`（竞品池全员） | `competitor_pool` 中 `removed_at IS NULL` 的全部 ASIN，不管是否还在榜 | **是（硬门禁）** |
| `candidate_profile`（候选店铺画像） | 本轮 4 榜里的去重 ASIN，且 `product_profiles` 中没有 `ok/terminal` 画像 | 否（软目标，见下） |

处理规则：

- **按 ASIN 去重，一轮每个 ASIN 只抓一次商品页。** 如果同一 ASIN 既是竞品池成员又是待补全候选，一次抓取同时满足两边：写竞品观察并更新画像。
- 串行、低并发、请求间隔；先保存原始商品页，再解析。
- 解析成功的商品页写入：
  - 若属于竞品池：写 `product_observations`（本轮）、更新 `product_profiles`（店铺画像）。
  - 若仅为候选项：更新 `product_profiles`（保存卖家店/品牌店/状态/时间），不写竞品池观察，也不长期每日追踪。
- 页面给出“明确不可售/不存在”的终止结果，也算本轮拿到最新状态（`outcome='unavailable'|'not_found'`），不阻塞；只有超时、验证码/机器人拦截、结构异常、ASIN 不一致等才记 `failed`。
- 自动重试结束后：
  - `pool_asin` 有失败 → 本轮 `failed`（不发布）；继续把其余目标做完，最后在错误清单里列出失败 ASIN；〔继续本轮〕只重抓失败/未完成项。
  - 只有 `candidate_profile` 失败 → 不阻塞发布；这些候选显示“店铺待补全”，下一轮自动重试；如果候选之后被你加入竞品池，它下一轮会变成硬目标。
- 原因为什么候选画像不阻塞：店铺是辅助信息，不应让一个异常候选页卡住整天的榜单 + 竞品池完整刷新；而竞品池数据是硬要求，绝不降级。**发布后摘要会分别显示“竞品池 x/x 已更新”和“候选店铺 y/z 已补全”。**

#### 发布（Publish）

只有以下条件同时满足，Worker 才在一个 SQLite 事务里把本轮 `status='published'`、`finished_at=now`，并把 `app_state.published_run_id` 指向本轮：

1. 本轮 4 个榜单快照全部通过门禁；
2. 本轮所有 `pool_asin` 目标都 `ok`（拿到成功或终止性结果）；
3. 没有待处理/重试中的硬目标。

任何硬目标失败，本轮保持 `failed`，旧发布不变。发布成功后：

- 页面自动切到本轮数据（轮询发现 `published_run_id` 变化）；
- 首页显示“刷新完成”，以及本轮竞品池 x/x 已更新、候选店铺补全 y/z；
- 周度派生缓存失效，下次打开周度/榜单页时按需重算；
- 本轮所有榜单/商品观察带同一 `run_id` 和采集日，视图不会混用不同轮次。

#### 发布后：候选入池在下一轮生效

- 看完本轮候选项后，你手动点“加入竞品池”；加入只改 `competitor_pool`，**不立即发网络请求**。页面顶部会提示“竞品池有变更，尚未包含在最近一轮刷新中；点刷新数据生效”。
- 下一轮刷新把它列为 `pool_asin` 硬目标；从那时起每轮都抓，掉榜也抓。
- 移出竞品池需确认；历史观察保留，不再参与后续刷新与当前分组。移出后若它还在榜，可能重新出现在候选项里。

### 3.5 周度分析何时计算

- 没有“周一 09:00 自动跑周报”这回事。周度是派生计算：在你打开周度/榜单/类型页时按需读取已发布快照并计算（可缓存）；刷新发布后缓存失效。
- 主视图默认展示**上一个完整自然周**（周一 00:00 至周日 24:00，Asia/Shanghai）；另提供“本周进行中”视图，随时按已发布快照计算并显眼标注“进行中/未定型”。
- 周度只依赖已发布榜单快照；候选/竞品池操作不影响“每周新品”结论。

---

## 4. 数据模型

### 4.1 关系

```text
refresh_runs 1 ── N refresh_targets
refresh_runs 1 ── N snapshots 1 ── N rank_observations
refresh_runs 1 ── N product_observations
refresh_runs 1 ── N raw_pages
products 1 ── 1 product_profiles
products 1 ── N product_labels
products 1 ── N product_observations
competitor_pool ── products（手动维护，removed_at IS NULL 为在池）
app_state.published_run_id → refresh_runs.id
```

要点：

- `rank_observation` 是“某商品在某榜某次快照中的名次与观察值”，不可变；
- `products` 只存商品主数据/缓存，不存“当前名次”；
- 一个 ASIN 可在多榜、多轮出现；唯一键只在单快照内约束；
- 所有时间存 UTC ISO-8601 文本；`report_date` 与周界用 `Asia/Shanghai` 算好后再存；金额用最小货币单位整数 + 币种，禁止混币比较；
- JSON 字段只在 SQLite 存为 TEXT，由应用层校验（Pydantic）。

### 4.2 核心表（SQLite 示意，字段节选）

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 一轮刷新；点击一次产生一行
create table refresh_runs (
  id            integer primary key autoincrement,
  report_date   text not null,             -- 点击当天，Asia/Shanghai，YYYY-MM-DD
  started_at    text not null,             -- UTC ISO-8601
  finished_at   text,
  status        text not null check (status in ('running','failed','interrupted','published')),
  error_summary text
);

-- 本轮每个目标：用于进度、重试、恢复
create table refresh_targets (
  run_id        integer not null references refresh_runs(id),
  kind          text not null check (kind in ('board','pool_asin','candidate_profile')),
  target_key    text not null,             -- board_id 或 ASIN
  required      integer not null,          -- board/pool_asin=1；candidate_profile=0
  status        text not null check (status in ('pending','ok','failed')),
  attempts      integer not null default 0,
  last_error    text,
  updated_at    text not null,
  primary key (run_id, kind, target_key)
);

-- 所有见过的商品主记录
create table products (
  asin               text primary key check (length(asin) = 10),
  title              text,
  brand              text,
  first_seen_at      text not null,
  last_board_seen_at text
);

-- 用户手动加入的长期跟踪名单；removed_at 为空表示在池
create table competitor_pool (
  asin       text primary key references products(asin),
  added_at   text not null,
  removed_at text,
  note       text
);

-- 候选店铺画像；候选或竞品池商品页成功后都会 upsert
create table product_profiles (
  asin              text primary key references products(asin),
  status            text not null check (status in ('ok','terminal','failed')),
  seller_store_id   text,                  -- 如 merchantID
  seller_store_name text,                  -- 如 Dynamene
  brand_store_id    text,                  -- 品牌店页面标识/路径
  brand_store_name  text,
  last_ok_at        text,
  last_attempt_at   text,
  last_run_id       integer references refresh_runs(id)
);

-- 通过门禁的榜单快照
create table snapshots (
  id             integer primary key autoincrement,
  run_id         integer not null references refresh_runs(id),
  board_id       text not null,
  captured_at    text not null,
  report_date    text not null,
  pages_ok       integer not null,
  items_valid    integer not null,
  parser_version text not null,
  field_coverage text not null default '{}',   -- JSON：价格/评分覆盖
  unique (run_id, board_id)
);

create table rank_observations (
  snapshot_id   integer not null references snapshots(id),
  board_id      text not null,
  asin          text not null references products(asin),
  rank_no       integer not null check (rank_no between 1 and 100),
  page_no       integer not null,
  title_raw     text,
  price_minor   integer,                   -- 可空；不要用 0 表示缺失
  currency      text,
  rating        real,
  ratings_count integer,
  image_url     text,
  raw_json      text not null default '{}',
  primary key (snapshot_id, asin),
  unique (snapshot_id, rank_no)
);

-- 竞品池每轮商品页的完整观察（只存已发布轮中 pool 目标的结果）
create table product_observations (
  id                integer primary key autoincrement,
  run_id            integer not null references refresh_runs(id),
  asin              text not null references products(asin),
  captured_at       text not null,
  outcome           text not null check (outcome in ('ok','unavailable','not_found')),
  price_minor       integer,
  currency          text,
  promo_text        text,                  -- 页面可见的 coupon/deal/折扣文案；可空
  rating            real,
  ratings_count     integer,
  in_stock          integer,               -- 1 / 0 / null 未知
  seller_store_id   text,
  seller_store_name text,
  brand_store_id    text,
  brand_store_name  text,
  bsr_json          text,                  -- 商品页 BSR 列表原样保留
  raw_page_id       integer,
  unique (run_id, asin)
);

-- 原始响应索引；文件在 data/raw/
create table raw_pages (
  id           integer primary key autoincrement,
  run_id       integer not null references refresh_runs(id),
  kind         text not null check (kind in ('board','product')),
  target_key   text not null,              -- board_id 或 ASIN
  page_no      integer,
  url          text not null,
  fetched_at   text not null,
  http_status  integer,
  content_hash text,
  storage_path text,
  parse_status text,
  error        text
);
```

其它：

- `product_labels`：`asin, taxonomy_version, dimension, label, is_primary, confidence, method(rule/llm/manual), evidence, locked, updated_at`，主键 `(asin, taxonomy_version, dimension, label)`；
- `app_state(key, value)`：保存 `published_run_id`、`schema_version` 等；
- `entity_notes`（可选）：竞品备注、人工校正记录；
- 派生表/视图：`daily_board_state`、`weekly_members`、`weekly_board_metrics`、`weekly_type_stats`、`weekly_overlaps`。

建议索引：

- `rank_observations(board_id, asin, snapshot_id)`、`rank_observations(snapshot_id, rank_no)`；
- `snapshots(board_id, report_date)`、`snapshots(run_id)`；
- `product_observations(asin, run_id)`、`product_observations(run_id, asin)`；
- `refresh_targets(run_id, status)`；
- `product_labels(taxonomy_version, dimension, label)`。

### 4.3 候选、竞品池、店铺的存储语义

- **候选项** = 最新已发布榜单快照里出现的 ASIN 去重后、剔除 `competitor_pool` 当前在池成员；来源榜作为徽标展示。例：四榜 400 条 → 399 行，其中 `B0GZ497B7Q` 显示“New Releases-Sets #1 / Best Sellers-Sets #51”。
- **候选店铺**来自 `product_profiles` 的最新 `ok` 画像；失败显示“店铺待补全”；`terminal` 显示“无有效商品页”；展示 `last_ok_at` 让你知道店铺信息是哪天识别的。
- **竞品池当前视图**使用 `app_state.published_run_id` 对应的 `product_observations`。发布门禁保证在池成员在该轮都有一行；刚加入但还没刷新的成员显示“待刷新”，不冒充最新。
- **店铺归属**：`product_observations` 同时存 `seller_store_*` 和 `brand_store_*`；默认按卖家店铺分组；可切按品牌店铺。两者缺失都归“店铺未知”。卖家换店只影响新观察，不改写历史观察；历史回看按那一轮的店铺算。
- **移出 / 重新加入**：移出不删历史；重新加入更新 `added_at`，下一轮开始再跟踪。
- **周度与竞品池解耦**：`weekly_*` 只从 `snapshots`/`rank_observations` 算，不 join `competitor_pool`；所以没入池的榜单商品仍参与周度新品/类型分析。

### 4.4 日状态（周度输入）

- 对每个 `(board_id, report_date)`：取该采集日**最后发布的**一轮该榜快照，作为 `daily_board_state(board, date)`。同一天多次点击且都成功，周度只用最后一次；当天更早的轮次仍在库中可审计，但不参与周度成员计算，避免“多点几次就多算在榜次数”。
- 如果当天后一次点击失败，则它没有发布，不覆盖已发布的日状态。
- 某榜某采集日没有任何已发布快照 → 该日对该榜是**缺失日**：周度不把缺失日里的商品当作“不在榜”；只把它从有效采集日中剔除。
- 周度计算只读取 `status='published'` 的轮次。

### 4.5 保留与备份

| 数据 | 保留策略 |
|---|---|
| `snapshots`、`rank_observations`、`product_observations`、`product_labels`、`refresh_runs`、`competitor_pool` 历史 | 永久保留（数据量很小） |
| 榜单原始 HTML（约 0.44 MB/页，8 页/天） | gzip 长期保留，支持 parser 重放 |
| 商品页原始 HTML（约 2.24 MB/页，约 400 页/天） | **默认只保留最近 14 天** + 失败页面；过期由任务在启动/刷新后清理；结构化观察永久保留 |
| 备份 | 每次成功刷新后或每天首次启动时复制 DB 到 `data/backups/`，保留最近 7 份；`data/` 整目录可手工拷贝迁移 |

> 按 400 页/天估算，商品页原始 HTML 约 0.9 GB/天（未压缩）；即使压缩也显著大于榜单页。**绝不能把商品页 HTML 原档无限期全留。**

---

## 5. 采集与解析设计

### 5.1 配置示意

```yaml
marketplace: US
report_tz: Asia/Shanghai
locale: en_US
currency: USD

# 唯一触发方式：manual；没有 schedule/cron
refresh:
  concurrency: 1
  board_retries: 2
  product_retries: 2
  board_min_interval_ms: 1500
  product_min_interval_ms: 1000
  stop_on_captcha: true

weekly:
  lookback_days: 28
  history_min_days: 21          # 28 天回看中至少 21 个有效采集日
  prev_week_min_days: 4         # 上一周 7 天中至少 4 个有效采集日才判回榜

retention:
  board_raw_keep_all: true
  product_raw_days: 14
  keep_failed_raw: true

boards:
  - id: us.13749881.bestsellers
    category_node: "13749881"
    board_type: bestsellers
    page_url: "https://www.amazon.com/gp/bestsellers/home-garden/13749881/"
    expected_pages: 2
    expected_items: 100
  - id: us.13749881.new_releases
    category_node: "13749881"
    board_type: new_releases
    page_url: "https://www.amazon.com/gp/new-releases/home-garden/13749881/"
    expected_pages: 2
    expected_items: 100
  # 另外两个 board：13159327011 的 bestsellers / new_releases
```

`report_tz` 默认 `Asia/Shanghai`（可改，但一经确定不要中途改）；`board_type` 只枚举 `bestsellers` / `new_releases`。以上超时/间隔/重试数是示例初值，PoC 实测后调。

### 5.2 适配器边界

```python
class BoardFetcher(Protocol):
    def fetch(self, board: Board, page: int) -> RawBoardPage: ...

class BoardParser(Protocol):
    def parse(self, raw: RawBoardPage) -> ParsedBoardPage: ...

class ProductFetcher(Protocol):
    def fetch(self, asin: str) -> RawProductPage: ...

class ProductParser(Protocol):
    def parse(self, raw: RawProductPage) -> ParsedProductPage: ...
```

`ParsedBoardPage` 至少含 `board_id, page_no, observed_ranks: dict[asin, rank_no], cards: dict[asin, CardFields], warnings, parser_version`。  
业务层只依赖这些契约；直接 HTTP / 浏览器渲染 / 持牌 API 只换 Fetcher；页面改版只换 Parser。周度、分类、店铺分组、UI 不感知取数方式。

### 5.3 榜单 Parser 要点

1. **名次来源**：每页 `[data-client-recs-list]` 的内嵌 JSON；这是本次实测拿到 50 条/页、完整 Top 100 的关键。不要把渲染卡片数（30）当完整条数。
2. **卡片来源**：解析已渲染的 30 张卡片，取标题、价格、评分、评论数、图片。价格/评分可空。
3. **前 30 名以外的 70 条**：名次和 ASIN 有，卡片丰富字段可能缺失；候选列表缺标题时用商品页画像/历史缓存补全，不阻塞快照。
4. **原始与解析分离**：原始 HTML 按 `data/raw/boards/YYYY/MM/DD/{run_id}/{board_id}/page-N.html.gz` 存；解析结果另存 JSON/入库；解析器版本写入快照。
5. **契约测试**：用 `tests/fixtures` 的真实页做 fixture，断言每页 50 条、两页合并名次恰为 1..100、ASIN 唯一、ASIN 格式合法。页面改版先测试失败，不是等周报出怪数。

### 5.4 商品页探针：抓什么、怎么判

**字段**（候选画像只需要店铺；竞品池观察要全量）：

- 卖家店铺：从 `Sold by` 的 `merchantID` / `sellerProfileTriggerId` 及显示名解析（不得把 `Sold by Amazon.com` 等自营和第三方混淆）；
- 品牌店铺：从 `bylineInfo` 的 `Visit the ... Store` 链接解析；没链接时为空；
- 价格（最小货币单位 + 币种）、页面可见的优惠/券/折扣标记与文案（可空）；
- 评分、评分数；
- 可售/库存状态：页面是否明确“缺货/Currently unavailable/不可售”，或可加入购物车等；拿不准记未知，不硬猜；
- 商品页 BSR 列表：原样记录（可能多个类目）；展示时可选取相关类目，**但绝不与榜单名次混为一谈**；
- 标题、品牌、图片等缓存；如果页面发生 ASIN 跳转，校验最终 ASIN 与请求 ASIN 一致，不一致记失败。
- 样例实测没有 `Date First Available`，所以不依赖它。

**终止状态 vs 抓取失败：**

| 结果 | 例子 | 记录 | 是否算“本轮最新” |
|---|---|---|---|
| 成功 `ok` | 正常商品页 | 全量观察 + 画像 | 是 |
| 终止 `unavailable` | 明确缺货/不可售 | `outcome='unavailable'`，字段可空 | 是（商品状态本身就是最新） |
| 终止 `not_found` | 页面可靠表明商品不存在/已删除 | `outcome='not_found'` | 是 |
| 失败 `failed` | 超时、验证码/机器人拦截页、结构异常、ASIN 不一致 | 重试；仍失败则目标失败 | 否；竞品池目标会阻塞发布 |

> 验证码/拦截页**绝不能**当成“商品下架/不存在”。识别不确定时宁可记失败、重试，也不产出错误状态。

**缓存与作用域：**

- 竞品池成员：**每轮必抓一次**，不因上轮抓过就跳过（你要的是“所有竞品最新”）。
- 候选项：只对 `product_profiles` 无 `ok/terminal` 画像的新 ASIN 补一次；已有画像不再每天重抓（加入竞品池后随池每轮更新）；新候选每轮增量补；画像失败的下轮自动重试。
- 同一 ASIN 同一轮只抓一次；既在池又在待补全候选时，一次抓取同时满足两者。

### 5.5 榜单完整性门禁

每次榜单采集只有同时满足以下条件才产生完整快照：

- 两页 HTTP 成功，且不是验证码/机器人拦截页；
- 每页内嵌名次记录恰好 50 条，第 1 页 1–50、第 2 页 51–100；
- 合并后 100 个唯一 ASIN、100 个唯一名次，名次集合恰好 `{1..100}`；
- 所有 ASIN 符合 `^[A-Z0-9]{10}$`；
- 原始页内容 hash 已记录，parser_version 已记录。

**不进入硬门禁的字段**：价格、评分、评论数、图片、标题、品牌、徽章、是否可售。它们可因 A/B、懒加载、优惠或缺失而变化；每个快照记录 `field_coverage`（如 price/rating 覆盖数）在数据质量页展示。

失败处理：单页重试（退避 + 抖动）→ 仍失败则榜单目标失败 → 本轮不发布 → UI 列失败榜单 →〔继续本轮〕只重试失败项。**不把失败当掉榜。**

### 5.6 访问节奏与合规

- 唯一触发是用户点击；平时零请求。一次点击约 8 个榜单页 + 候选/竞品商品页（约 400 个，去重后）。串行、1 并发、请求间留间隔；约 400 个商品页的耗时与等待（7–20 分钟量级）已经过你确认。
- 固定采集上下文：`marketplace=US`、`locale=en_US`、`currency=USD`、配送地/语言头；每次记录实际返回的币种/配送地到 `collect_context`，发现与预期不符时在质量页提示。
- 不使用验证码破解、代理轮换伪造、登录/买手工具等绕过手段；检测到验证码/风控页就停止并提示。
- 若直接 HTTP 不可用、被限流或条款不允许：切到持牌数据服务或浏览器渲染适配器；这些只替换 Fetcher。
- **合规说明**：本方案是技术架构，不构成法律意见。Amazon 页面数据受其使用条款、robots 及适用法律约束；长期/商用前应确认授权。个人低频研究也不等于自动获得许可。

### 5.7 数据源选型（PoC 时再定最终供应商）

| 方式 | 适合 | 优点 | 要注意 |
|---|---|---|---|
| 自建低频 HTTP 采集（默认 PoC） | 个人研究、验证字段 | 零采购成本、字段透明 | 页面改动/风控风险；须先核对条款；不保证长期可用 |
| 持牌数据/抓取 API（Bright Data、Oxylabs、Apify、SerpApi、DataForSEO 等） | 长期稳定、商用 | 合同与地区能力、相对稳定 | 有成本；需试用确认是否覆盖这两个榜完整 Top100 且给名次 |
| 浏览器渲染（Playwright） | 页面改版兜底/需要完整卡片 | 更接近真实浏览器 | 慢、重；仍受条款约束；仅作 fallback |
| 商品/历史 API（Keepa 等） | 价格、BSR 历史、属性补全 | 历史丰富 | 榜单展示名次口径不同；不能替代本轮榜单快照 |
| Amazon 官方 API（PA-API / SP-API 等） | 合规商品数据 | 官方 | 是否提供目标榜完整 Top100 需按当期文档确认 |

**默认**：先按自建低频 HTTP 做 PoC/自用；保留 Fetcher 适配器，若你后续希望长期稳定或商用，再换持牌源。无论哪种来源，都必须能覆盖“4 榜 Top100 名次 + 商品页店铺/指标”两类数据。

---

## 6. 周度新品与排名变化（按采集日）

### 6.1 时间口径与日状态

- `REPORT_TZ` 默认 `Asia/Shanghai`；周界为**周一 00:00**到周日 24:00。
- 一轮刷新的 `report_date` = 点击时报告时区的日期；该轮所有榜单/商品数据归到这一个采集日。即使刷新跨过午夜也不拆成两天。
- `daily_board_state(b, d)` = 榜单 `b` 在采集日 `d` 的**最后一个已发布轮次**的快照。一天多次成功刷新只取最后一次；早先的轮次留库审计但不参与周度计数。
- 某日没有已发布轮次 → 对所有榜单都是缺失日。缺失日既不增加也不减少成员；不算“掉榜”。
- 周度计算只使用 `status='published'` 的轮次。

### 6.2 核心定义

设 `W` 为某自然周，`B` 为某榜（如 `us.13159327011.new_releases`）：

| 名称 | 定义 | 说明 |
|---|---|---|
| `week_days` | `W` 内有已发布多榜轮次的采集日（有效采集日）集合 | 可能 0–7；页面显示“有效采集日 3/7” |
| `cur` | `W` 内所有 `daily_board_state(B, d)` 中出现过的 ASIN 并集 | 周内至少上过榜 |
| `hist_days` | `[W_start−28d, W_start)` 内的有效采集日 | 回看窗口默认 28 天 |
| `hist` | `hist_days` 的日状态并集 | |
| `prev_days` | `[W_start−7d, W_start)` 内的有效采集日 | 上一周覆盖 |
| `prev` | `prev_days` 的日状态并集 | |
| `window_days` | `hist_days` 的天数 | 显示“回看覆盖 x/28 天” |
| `prev_count` | `prev_days` 的天数 | 显示“上周覆盖 x/7 天” |
| `history_ok` | 首个有效采集日 ≤ `W_start−28d`，且 `window_days ≥ 21` | 默认门槛，可配置 |
| `prev_week_ok` | `prev_count ≥ 4` | 单独门槛 4/7；不满足时不能判回榜 |
| `new_to_board` | `history_ok` 且 `asin ∈ cur` 且 `asin ∉ hist` | 本周新上榜；不是“新上市” |
| `reentry` | `history_ok` 且 `prev_week_ok` 且 `asin ∈ cur ∩ hist` 且 `asin ∉ prev` | 老面孔回榜，不混入新品 |
| `continuing` | `asin ∈ cur ∩ prev` | 连续在榜 |
| `limited_history` | `history_ok = false` 且 `asin ∈ cur` | 冷启动/覆盖不足，显示“历史不足，暂不判定新品” |
| `unknown_transition` | `history_ok` 且 `asin ∈ cur ∩ hist` 且 `asin ∉ prev` 且 `prev_week_ok=false` | 上周覆盖不足，无法确认是回榜；不强行叫 reentry/new |
| `rank_best` | `W` 内该 ASIN 在日状态中的最小 `rank_no` | 周内最佳 |
| `rank_latest` | `W` 内最后一个有效采集日的名次 | 周内最新 |
| `rank_delta_best` | 上周 `rank_best − 本周 rank_best`；正数=排名上升 | 仅当 `prev_week_ok` 且两边有数才有值 |
| `on_days` | `W` 内日状态包含该 ASIN 的有效采集日天数 | 例 4/5 |
| `appearances` | `on_days / |week_days|` | 按采集日去重；不再用原始快照数当分母 |
| `is_dual_board` | 同一 ASIN 在本周同一类目同时出现在 Best Sellers 与 New Releases | 跨类目分开看；不混排名 |

业务信号（可叠加，不是互斥状态）：

- `releases_new_face`：`new_to_board` 且来源榜是 New Releases → 界面叫 **“新品榜新面孔”**；
- `bestseller_breakout`：`new_to_board` 且来源榜是 Best Sellers → **“热销榜新晋”**；
- `dual_board_new`：`new_to_board` 且本周同类目两榜都出现 → **“双榜新”**；
- `launch_date_evidence`（可选）：若商品页/补全得到日期且距首次观察 ≤30 天，记录为证据；拿不到就空，不用它否定榜单信号。

**关于 `history_ok` 与手动刷新**：默认 21/28 个有效采集日。若你经常只工作日点，28 天窗口可能只有约 20 天，系统会持续提示“历史不足”。这是诚实的结果，不是 bug：要么多刷几天，要么接受更低覆盖率（把它改成配置项如 18/28，并接受“新品”判断更可能是误报）。页面始终显示窗口覆盖天数，不能静默换门槛。

### 6.3 伪代码

```python
LOOKBACK = timedelta(days=28)
HISTORY_MIN_DAYS = 21      # 可配置
PREV_WEEK_MIN_DAYS = 4     # 可配置

def compute_week(board, week_start):            # week_start = 周一 00:00（Asia/Shanghai）
    D = daily_states(board)                     # {report_date: {asin: rank_no}}，只含已发布
    week_days = [d for d in D if week_start <= d < week_start + timedelta(days=7)]
    hist_days = [d for d in D if week_start - LOOKBACK <= d < week_start]
    prev_days = [d for d in D if week_start - timedelta(days=7) <= d < week_start]

    cur, hist, prev = union_days(D, week_days), union_days(D, hist_days), union_days(D, prev_days)
    history_ok = bool(D) and min(D) <= week_start - LOOKBACK and len(hist_days) >= HISTORY_MIN_DAYS
    prev_ok = len(prev_days) >= PREV_WEEK_MIN_DAYS

    for asin in cur:
        if not history_ok:
            status = "limited_history"
        elif asin not in hist:
            status = "new"
        elif asin not in prev:
            status = "reentry" if prev_ok else "unknown_transition"
        else:
            status = "continuing"
        # 另算 rank_best、rank_latest、rank_delta_best（需 prev_ok）、on_days、appearances、is_dual_board
```

### 6.4 防止“假新品”的规则

1. **只认已发布完整快照**：失败/拦截/不完整的结果不进入任何成员集合；失败不是掉榜。
2. **缺刷日不算不在榜**：这些日期被排除；`hist` 是观察到的日状态并集。缺刷可能漏掉短命新品，但不会制造假新品。
3. **不以一次快照判 new**：`hist` 是 28 天日状态并集；只要回看窗口里任一天出现过，就不是 `new`。
4. **历史不足就降级**：首 28 天或回看有效日不足 → `limited_history`/“历史不足”，不输出确定新品结论。首周所有商品都只是首次入库。
5. **回榜单独标记**：`hist` 有、上周没有、本周又有 → `reentry`；上周覆盖不足 → `unknown_transition`，不冒充新品或回榜。
6. **同日多刷只算一天**：周度用当天最后发布的日状态；同一天多点几次不会让 `appearances` 虚高。
7. **字段缺失不等于商品不存在**：价格/评分缺失不影响名次与成员；证据始终可查。
8. **竞品池不参与**：是否加入竞品池不影响周度新品/类型统计。

### 6.5 周报输出

- 状态计数：new / reentry / continuing / limited_history / unknown_transition；
- 本周新上榜列表（含“新品榜新面孔 / 热销榜新晋 / 双榜新”信号）；
- 排名上升/下降 Top N、周内最佳/最新名次；
- 双榜出现列表；
- 类型分布与周环比；
- 数据质量：有效采集日 x/7、回看覆盖 x/28、完整快照数、字段覆盖；
- 页面默认选“上一个完整周”；“本周进行中”另外标识、随时重算、不当作最终结论。

---

## 7. 分类体系与实现

### 7.1 为什么不用一个扁平“类型”

标题里形态、材质、风格、功能经常同时出现：

- “No Hook Waffle Shower Curtain with Snap in Liner Set, 3 in 1”：形态=帘+衬套装，材质/工艺=华夫格，风格=纯色，功能=免挂钩、可拆内衬；
- “4 Piece … with Non-Slip Rugs, Toilet Lid Cover and Bath Mat”：形态=多件套，主题可能卡通/节日；
- “Custom Shower Curtain with Photo”：形态=单幅浴帘，风格=照片定制，材质未知。

拼成“卡通多件套圣诞款”会导致标签爆炸、样本稀疏。采用**维度化、多标签、带置信度**的体系。

### 7.2 初始分类维度（taxonomy v1）

| 维度 | 类型 | 初始标签（代码键） | 典型线索（仅示意） |
|---|---|---|---|
| `form` 形态 | 单选主标签 | `single_curtain` 单幅浴帘；`curtain_liner_set` 浴帘+内衬/帘衬套装；`bathroom_bundle` 多件套件（含地垫/马桶盖套等）；`unknown` | 3-in-1 / with liner / snap-in liner / curtain & liner；4 pcs / piece / with rug / bath mat / toilet lid cover |
| `material` 材质/工艺 | 单选主标签 | `peva_plastic`；`plain_fabric` 普通布艺/涤纶；`waffle` 华夫格；`linen_cotton` 亚麻/棉麻质感；`lace_sheer` 蕾丝/纱；`tufted_textured` 簇绒/压花/提花；`other_unknown` | PEVA / plastic / clear；polyester / microfiber；waffle；linen / cotton；lace / sheer；tufted / embossed / jacquard |
| `style` 风格/主题 | 多标签 | `solid_neutral` 纯色/极简；`boho_farmhouse` 波西米亚/农场；`floral_botanical` 花卉植物；`stripe_plaid_geo` 条纹/格纹/几何；`holiday_seasonal` 节日/季节；`cartoon_kids_animal` 卡通/儿童/动物；`vintage_coquette_gothic` 复古/少女/哥特；`personalized_custom` 个性化/照片；`humor_text` 趣味文字；`other_unknown` | boho / farmhouse / rustic / tassel；floral / botanical / eucalyptus；Christmas / holiday / snowman；Stitch / cartoon / kids / puppy；lace / ruffle / bow / coquette |
| `features` 功能特性 | 多标签 | `no_hook_ringless` 免挂钩；`snap_in_liner` 可拆内衬；`mesh_top_window` 网顶窗；`weighted_hem_magnets` 加重下摆/磁铁；`water_repellent` 防水防泼；`washable` 可洗；`with_hooks` 含挂钩；`with_valance` 带帷幔；`pocket` 带口袋 | no hook / ringless；snap-in / removable liner；mesh top / window；weighted hem / magnets；waterproof / water repellent；machine washable |
| `size` 尺寸（可选） | 单选 | `standard_72x72`；`extra_long`（如 72×84）；`stall_short`（如 36×72、72×48、72×65）；`custom_other`；`unknown` | 正则提取 `72x72`、`72"x84"`、`36x72` 等；统一英寸表示 |

说明：

- `form`、`material` 尽量单选主标签；`style`、`features` 多标签；颜色族后续可选。
- 材质冲突按更具体工艺优先（“Waffle … Cotton”主材质记 `waffle`，棉为补充线索）；证据原文保留。
- 榜单类目只作弱先验/来源，不等同于 `form`：套装类目也可能有单幅浴帘。
- 风格可叠加；`solid_neutral` 与其他图案标签冲突时由规则优先级与复核处理。

### 7.3 分类流水线

**第 1 层：规则（默认；不依赖外部服务）**

- YAML 规则：`dimension, label, regex/短语, priority, stop_conditions, version`；每条产出 `evidence` 原文片段。
- 示例：
  - `form=curtain_liner_set`：`3\s*in\s*1`、`with\s+(snap[- ]?in|removable)?\s*liner`、`curtain\s*(&|and)\s*liner`；
  - `form=bathroom_bundle`：`\b4\s*(pcs|piece)\b`、`with\s+rug`、`bath\s*mat`、`toilet\s*lid\s*cover`；
  - `features=no_hook_ringless`：`no[- ]?hook`、`ringless`（别误把 “no hook” 当内衬）；
  - `style=holiday_seasonal`：`christmas|xmas|snowman|holiday|new year`。
- 规则命中词、版本、冲突写入日志/`evidence`。

**第 2 层：LLM 兜底（可选，默认不启用；只补规则没把握的维度）**

- 输入标题 +（可选）要点/属性；英文原文；只返回词表内标签 + 证据；允许 `unknown`；不得编造未出现的特征。
- 输出固定 JSON；Pydantic/JSON Schema 校验；词表外输出丢弃并标 unknown。
- 缓存键：标题 hash + 要点 hash + `taxonomy_version` + `prompt_version` + `model`；只对首次或文本变化商品调用。
- 低置信、冲突、空标题 → `unknown`/低置信 + 复核队列；不猜。
- 需要你在设置里填 API key 后才启用；不启用时规则 + 人工同样可用。

**第 3 层：人工复核**

- 看板提供“待复核”队列（低置信、冲突、无标签）；支持改主标签、增删多标签、备注。
- 人工修改写 `method='manual', locked=true`，自动重跑不覆盖；修改记录可追溯。
- 人工确认样本沉淀为黄金集，用来调规则/提示词；样本足够再考虑轻量模型。

### 7.4 质量评估

- 先手工标注 100–200 条分层样本（跨四榜/形态/材质/风格，含“仅 lid cover”“带 liner 但标题含糊”等边界），做黄金集。
- 分维度评估：主标签 exact match / macro-F1；多标签 micro-F1；覆盖率（至少一个有效标签）；人工复核率；unknown 率。不把准确率汇总成一个数。
- 版本管理：`taxonomy_version + rules_version + prompt_version + model`；历史周报固定引用当时版本；改版先离线重跑黄金集再决定是否重算历史。

---

## 8. 看板与交互

### 8.1 页面结构（本地浏览器，中文界面）

| 页面 | 内容 | 主要操作 |
|---|---|---|
| 首页 / 刷新 | 大按钮〔刷新数据〕；上次完整刷新时间/采集日；运行中进度条；本轮摘要；快捷入口 | 刷新、继续本轮/重试失败项、放弃本轮 |
| 周度新品 | 默认上一个完整周 + 周次选择 + “本周进行中”标识；状态/类目/榜单/类型/价格/评分/排名筛选；新上榜列表 | 筛选、导出 CSV/Excel、查看商品轨迹 |
| 榜单明细 | 任意周/榜完整 Top 100；名次变化、首次发现、在榜天数 | 切换周/榜、点商品看历史 |
| 候选项 | 最新已发布四榜候选项；来源榜、排名、标题、价格、评分、卖家店/品牌店；勾选/批量加入竞品池 | 加入竞品池、按店铺筛选 |
| 竞品池 | 按卖家店铺分组（可切品牌店）；组内竞品最新指标与上次对比；掉榜也显示；待刷新新成员标出 | 移出竞品池（确认）、切换店铺口径、查看单商品历史 |
| 类型分析 | 形态/材质/风格/特性分布、新上榜构成、周环比、价格带/评分概览 | 筛选、导出 |
| 数据与设置 | 刷新历史、失败详情、有效采集日覆盖、字段覆盖、分类待复核、保留设置 | 重试失败项、人工改标签、查看日志路径 |

**傻瓜化约束**：主路径只靠 1 个刷新按钮 + 顶部导航；不要求命令行；不要求填配置才能启动；重要状态用中文直白文案；破坏性操作才用确认；筛选器默认值就是最常用视图。

### 8.2 刷新与进度条（界面核心）

- 平时页面顶部显示：`上次完整刷新：2026-12-18 09:25 · 采集日 2026-12-18 · 竞品池 120/120 已更新`。
- 点击后按钮禁用，进度区示例：

```text
正在更新…（下面仍是上次完整数据，避免半新半旧）
榜单 4/4 ｜ 候选店铺 318/399 ｜ 竞品池 87/120 ｜ 失败待重试 0
已用 06:42
```

- 进度按目标完成数算；阶段清晰：榜单 → 候选店铺画像 + 竞品池探针 → 发布。无虚假 ETA；可显示已用时间和已完成/总数。
- 完成时自动切换（Streamlit rerun/刷新）并显示：“本轮刷新完成 · 竞品池 120/120 已是最新 · 候选店铺 396/399（3 个待补全，不影响本轮）”。
- 失败时红色提示：“本轮未完成：2 个竞品抓取失败、1 个榜单失败”——列出具体 ASIN/榜单和原因摘要，按钮〔重试失败项〕〔放弃本轮〕；**绝不显示绿色完成，也不用旧数据冒充最新**。
- 整轮运行期间，其他页面可浏览，但都标注“当前为上一轮完整数据”；不允许加入/移出竞品池或再次触发刷新。
- 如果首次启动没有已发布数据：首页大按钮+空状态引导“点〔刷新数据〕，首次需要约…”。

### 8.3 候选项页

- 一行一个唯一 ASIN，跨榜重复合并一行，来源徽标显示各榜名次（样例 `B0GZ497B7Q` 双榜）。
- 列：复选框、ASIN、标题、来源榜、当前排名、价格、评分/评分数、卖家店铺、品牌店铺、画像时间、操作。
- 筛选：来源榜/类目、卖家店铺、品牌店铺、价格区间、评分、关键词、仅看未入池/已入池。搜索 ASIN。
- 操作：逐条〔加入竞品池〕；勾选后〔加入竞品池（已选 n）〕；“本页全选/本榜全选”也是手动确认，不是自动入池。
- 店铺为空时显示“店铺待补全”并保留画像重试状态；显示画像识别时间。画像过旧提示（入池后会每轮刷新）。
- 加入成功后行标“已加入 · 下次刷新开始跟踪”；顶部提醒需要刷新。

### 8.4 竞品池 / 店铺页

- 默认按**卖家店铺**分组：每个店铺一张卡片/一组，展示店铺名、竞品数、组内列表；一键切“按品牌店铺”；两组都识别不了的商品归“店铺未知”。
- 每行主要指标：ASIN/标题缩略、价格、优惠标记、评分、评分数、商品页 BSR、可售状态、最近更新时间、较上轮价格/评分变化（可空）。当前店铺取值来自本轮观察。
- 掉出榜单的竞品照常显示并标“当前未在榜单（继续跟踪）”；在榜的显示当前榜位。
- 待刷新新成员单独一组/标记“待下次刷新”，不显示旧商品数据冒充本轮。
- 〔移出竞品池〕需确认，说明“历史保留；停止每轮更新”；不做自动移出。
- 可点开某 ASIN 看它的商品页观察历史（价格/评分/BSR/店铺）与榜单名次轨迹（两条线分开标注口径）。

### 8.5 指标与导出

- 周度：各状态数量、rank_best、rank_latest、rank_delta_best、双榜信号、在榜天数/有效采集日、类型分布与周环比。
- 竞品池：价格、优惠标记、评分、评分数、商品页 BSR、可售状态、卖家/品牌店铺、店铺分组数；可选按店铺中位价/评分（注意有效样本数）。
- 分类：各维度的有效标签覆盖、低置信/待复核数。
- 导出：当前筛选结果 CSV/Excel；带“数据截至（采集日/发布时间）”“缺失字段说明”“有效采集日/历史覆盖”。**不要从名次推算销量或销售额。**

### 8.6 日常使用路径

1. 双击桌面 `启动.bat` → 浏览器打开本地页面（无需登录）。
2. 首次：点〔刷新数据〕→ 看进度（首轮含约 400 条候选店铺画像，较久）→ 完成后进“候选项”，按店铺/类型挑人加入竞品池。
3. 以后每天（或你想看时）：打开 → 点〔刷新数据〕→ 等进度条 → 完成后看周度新品、竞品池、类型分析。
4. 加入/移出竞品池后，页面提示“下次刷新生效”；无需其他设置。

---

## 9. 技术选型、工程结构与部署

### 9.1 技术栈

| 层 | 选择 | 说明 |
|---|---|---|
| 语言/运行时 | Python 3.12 | 抓取、解析、分析、看板同语言 |
| HTTP/解析 | httpx + lxml | 轻量；XPath 解析；保留原始响应 |
| 数据校验 | Pydantic v2 + 自定义契约检查 | parser 输出和 LLM 输出都校验 |
| 数据库 | SQLite（WAL）+ SQLAlchemy + Alembic（或等价迁移） | 单机单用户足够；不要 PostgreSQL/Redis/Celery |
| UI | Streamlit | 本地浏览器；表格、筛选、下载、进度轮询；只绑定本机 |
| 刷新 Worker | 独立 Python 子进程（`python -m rankwatch.cli refresh --run-id N`） | 不绑 Streamlit 回调；进度写 SQLite；UI 每秒轮询；单实例锁放 DB |
| 分类 | YAML 规则 + 可选 LLM API | 规则默认；LLM 需自行填 key |
| 导出 | csv + openpyxl | 一键下载 |
| 原始存储 | 本地 gzip 文件（`data/raw/`） | 榜单长期；商品页 TTL 14 天（默认） |
| 测试 | pytest + 真实 HTML fixture + 合成快照/模拟 Fetcher | 覆盖 parser、门禁、状态机、周度、分类 |
| 启动 | `启动.bat`（后续可 PyInstaller 打包） | 双击启动应用并打开浏览器 |

**不引入**：APScheduler/cron/任务计划、消息队列、对象存储、云端数据库、用户体系。

### 9.2 目录结构（建议）

```text
shower-rank/
  pyproject.toml
  run.bat                     # 双击启动
  config/
    boards.yaml               # 4 个榜
    taxonomy.yaml             # 分类维度/标签
    rules.yaml                # 关键词/正则规则
    settings.yaml             # 时区、覆盖门槛、限速、TTL
  data/                       # 运行时生成，不进版本库
    rankwatch.db
    raw/boards/YYYY/MM/DD/...
    raw/products/YYYY/MM/DD/...
    backups/
    exports/
  src/rankwatch/
    app.py                    # Streamlit 入口
    config.py
    domain.py                 # Board/ParsedBoardPage/ParsedProduct 等
    db.py                     # SQLite 连接/迁移/事务
    fetch/
      base.py                 # 协议
      http.py                 # 直接 HTTP 适配器
      browser.py              # 可选 fallback
      provider.py             # 可选持牌数据源
    parse/
      board_zg.py             # 内嵌名次 JSON + 卡片 DOM
      product_dp.py           # 店铺/价格/BSR/库存
    refresh/
      runner.py               # refresh_run 状态机、重试、续跑、发布
      board_stage.py
      product_stage.py
      progress.py
    weekly/
      days.py                 # daily_board_state
      engine.py               # new/reentry/rank 变化
      metrics.py
    classify/
      rules.py
      llm.py
      service.py
    repo/
      models.py
      queries.py
    ui/
      pages/                  # 各页面
      components.py           # 进度条、状态条、空状态
    export.py
    cli.py
  tests/
    fixtures/                 # 真实页面（可脱敏）
    test_parser_board.py
    test_parser_product.py
    test_gate.py
    test_refresh_state_machine.py
    test_weekly_days.py
    test_taxonomy.py
  migrations/
```

边界：`parse` 不访问数据库/网络；`weekly` 只读已发布数据；`ui` 不直接发请求；`refresh` 统一写状态与发布；`Fetcher` 不碰业务表。

### 9.3 本机运行

- **启动**：`启动.bat` → 启动本地 Streamlit（只监听 `127.0.0.1`）并打开默认浏览器；数据目录 `data/`。
- **刷新**：按钮触发 Worker 子进程；UI 轮询 DB。Worker 独立于页面 rerun；如果页面关闭，Worker 可能继续或被系统终止，下次启动根据 `running`/`interrupted` 状态允许继续或重试。避免 HMR/热重载把任务状态搞乱。
- **并发/锁定**：DB 的唯一索引/锁行保证同时只有一轮 running；双击两次也不会并发抓。
- **无定时任务**：电脑关机/休眠不产生任何“欠账”；漏掉的日子由周度覆盖逻辑表达。
- **备份**：启动/刷新后复制 DB 到 `data/backups/`（保留 7 份）；数据目录可整体拷贝迁移。
- **配置**：`settings.yaml` 修改后重启生效；UI 设置页只展示关键只读参数与数据质量，不要求普通用户改配置。

### 9.4 测试策略

| 层次 | 重点 |
|---|---|
| Parser 契约 | 用 `tests/fixtures` 8 个榜单页 + 1 个商品页 fixture；断言 4 榜名次 1..100、ASIN 唯一、店铺字段、BSR/价格解析；页面改版先失败 |
| 门禁 | 缺页、重复 ASIN、重复名次、缺名次、验证码页、条数不足均拒绝；价格/评分缺失仍通过 |
| 刷新状态机 | 用假 Fetcher：4 榜成功；某榜失败→无发布；竞品池某 ASIN 失败→无发布；候选画像失败→可发布并标待补全；重试→发布；重复点击锁；中断恢复；同日第二轮的日状态覆盖关系 |
| 周度 | 合成日状态：同日多轮只取最后；缺日不算掉榜；28 天覆盖 20 vs 21 天；上周 3 vs 4 天；冷启动 limited_history；reentry/continuing/unknown_transition；跨周界时区 |
| 分类 | 规则单测；黄金集分维度评估；人工锁定不被覆盖；LLM 输出非法时 unknown |
| UI/集成 | 进度条/按钮禁用/失败文案；候选项加入→下轮纳入；店铺分组 toggle；导出字段 |

### 9.5 备份与恢复

- 备份范围：SQLite DB + config；原始 HTML 可选（结构化和榜单原档才关键；商品页原档短期可不备份）。
- 恢复：停止应用 → 用最近备份替换 `data/rankwatch.db` → 启动；派生的周度缓存可重建。周度/标签重算成本低。
- 每次刷新成功与每次启动各触发生成一份备份，保留最近 7 份，避免手动忘记。

---

## 10. 风险与合规

| 风险 | 影响 | 缓解 |
|---|---|---|
| Amazon 页面/结构改动 | 采集失败或漏数据 | Parser 版本化 + 真实 fixture 契约测试 + 原始页归档 + 可切 Fetcher/fallback |
| 约 400 个商品页串行抓取被限流/验证码 | 当轮未完成，影响体验 | 单并发、间隔、退避、失败停止并清晰提示；考虑商品页换成持牌源；不绕过验证码 |
| 手动刷新漏天 | 周度覆盖不足/短命新品漏掉 | 有效采集日/覆盖天数显式展示；`limited_history`；门槛可配置；不会把缺日当掉榜 |
| 历史不足误报新品 | 决策误导 | 首 28 天/覆盖不足不出确定新品；回榜与上周覆盖不足分开；页面标数据质量 |
| 候选店铺画像过期/识别失败 | 候选筛选不完整 | 显示识别时间；失败待补全下轮重试；入池后每轮刷新；允许按店铺未知筛选 |
| 卖家/品牌店混淆 | 分组错 | 分两个角色存；默认卖家并显示口径切换；不变更历史 |
| 商品页原档过大 | 磁盘爆 | 商品页 TTL 14 天 + 失败保留；结构化长期；监控 `data/raw` 大小 |
| 商品页 BSR 与榜单名次混淆 | 解读错误 | 分开字段/分开显示，UI 标注口径；不把 BSR 当榜单排名 |
| 分类歧义/新词/多标签冲突 | 筛选不准 | 多维、多标签、证据、置信度、人工复核、黄金集、unknown |
| 变体/父子 ASIN | 重复计数/错误合并 | 以榜单出现的 ASIN 为观测对象，不自动合并；未来再考虑 variant family |
| 季节性（圣诞等） | 把短期主题当长期趋势 | 风格标签 `holiday_seasonal`；按类型拆；同比以后再做 |
| 访问条款/授权 | 长期运行风险 | 正式运行前核对条款；优先官方/持牌数据；不提供绕过手段；保留 Fetcher 切换 |

---

## 11. 实施路线与验收

> 估算是粗量级，不含数据源采购/法务审批；具体以后开工时为准。
>
> 说明：以下路线与验收清单为设计阶段版本，保留作背景；实际落地范围与验收结果以 [实现与验收说明](IMPLEMENTATION.md) 为准。

### Phase 0：研究 + 架构（已完成）

- 4 榜及商品页低频率实测；原始页面归档到 `tests/fixtures/`；v0.1→v0.2 口径收敛。
- **产出**：本文件；实测结论见第 2 节。

### Phase 1：榜单周度核心（约 2–4 人日）

- 建 SQLite schema/迁移、配置、启动器；榜单 Fetcher/Parser/门禁；手动刷新第一版（可先仅榜单）；
- 周度引擎：按采集日去重、四状态、覆盖门槛、日状态、前周阈值；周度/榜单/类型页；CSV/Excel；
- 真实 fixture 测试 + 合成周度测试。

**验收**：4 榜每轮得到 100 连续名次；不完整时不出快照；同日多轮只取最后；缺日不算掉榜；冷启动无 new 误报；周度筛选/导出可用。

### Phase 2：候选项 + 竞品池 + 店铺 + 全量刷新（约 3–5 人日）

- 商品页 Fetcher/Parser（卖家/品牌店、价格、优惠、评分、评分/数、BSR、库存）；`product_profiles`；
- `competitor_pool` 手动加入/移出；候选项页 + 店铺筛选；
- refresh_run 状态机：4 榜 + 候选画像 + 竞品池目标；硬/软门禁；进度条；自动重试；继续本轮；中断恢复；整轮发布；
- 竞品池按店铺分组页、待刷新状态、单商品历史；产品页 TTL；导出。

**验收**：

- 点一次→有进度条；4 榜 + 竞品池全员成功才发布；任一竞品失败则无新发布、列出失败 ASIN、可重试；重试成功后发布；
- 池内掉榜商品仍被更新；当日新入池的在下轮生效；运行期间加入/移出禁用；
- 候选首轮全部补店铺（B），后续仅新候选补；候选失败不阻塞、显示待补全；
- 卖家/品牌店都存；默认按卖家分组；可切品牌；未知组存在；历史店铺不改写。

### Phase 3：分类、加固、打包（约 2–4 人日）

- 规则分类 + 人工复核；可选 LLM；黄金集；类型分析页接入；
- 数据质量/刷新历史页；日志；保留清理；备份/恢复；
- 稳定性：限流停止、错误文案、打包 `启动.bat`（或 PyInstaller）；1–2 周实际使用观察。

**验收**：分类可按维度筛选且证据可查；人工修改锁定；连续多天手动刷新稳定；备份可恢复；全流程无需命令行/无需改配置。

### 最终验收清单

- [ ] 个人本机双击可用；无登录/无定时/无云依赖。
- [ ] 4 榜完整 Top100 门禁生效；失败不发布、不误报掉榜。
- [ ] 候选自动发现但不自动入池；手动加入/移出；掉榜仍跟踪。
- [ ] 每轮 4 榜 + 竞品池全员更新后才切换数据；进度条与失败重试可用。
- [ ] 候选店铺画像 B 生效，可筛选；画像失败不阻塞。
- [ ] 店铺按卖家默认分组、可切品牌、未知单列；历史不篡改。
- [ ] 周度按有效采集日；同日多刷只算一天；首 28 天/覆盖不足不出确定新品；回榜单列。
- [ ] 类型多维标签可筛选、可导出；人工可改。
- [ ] 商品页原档不无限增长；DB 有备份。

---

## 12. 默认参数与待办

### 12.1 默认参数速查

| 项目 | 默认值 |
|---|---|
| 站点/类目 | amazon.com US；13749881 Shower Curtains；13159327011 Shower Curtain Sets |
| 榜单 | 每类目 Best Sellers + New Releases，共 4 个 board |
| 数据深度 | 每榜 Top 100（2 页 × 50 条） |
| 触发/节奏 | 仅用户手动点〔刷新数据〕；约每天一次；无 schedule |
| 报告时区 | Asia/Shanghai；周界周一 00:00；采集日 = 点击当天 |
| 周度门槛 | 回看 28 天；至少 21 个有效采集日；上周至少 4 个有效采集日 |
| 候选/竞品池 | 候选自动发现、手动入池；竞品池全员每轮硬门禁；掉榜继续 |
| 候选画像 | 店铺、品牌（B）；首轮补全部候选；之后只补新候选；失败不阻塞 |
| 店铺分组 | 默认卖家店铺；可切品牌店铺；未知单列 |
| 分类 | form（单选）+ material（单选主标签）+ style（多选）+ features（多选）+ size（可选）；规则默认，LLM 可选 |
| 预算/频率 | 自建低频 HTTP PoC；产品页原档保留 14 天；DB 备份保留 7 份 |
| 架构 | Python 模块化单体；SQLite；Streamlit 本地；独立 Worker；Fetcher 可切 |
| 默认“新品”含义 | 新上榜，不是新上市；“新品榜新面孔”只是业务信号 |

### 12.2 开工前只剩的默认确认（不是架构分叉，可按默认走）

1. **取数方式**：默认先自建低频 HTTP（PoC/自用）；若你要求商用级稳定或遇到条款限制，再换持牌源。你未指定采购预算，按默认即可开工。
2. **LLM 分类**：默认不接；仅规则 + 人工复核。若要自动补低置信标签，后续填 API key 即可开启。
3. **样本/阈值**：上述 21/28、4/7、14 天、7 份备份是可改参数；实际跑 2–3 周后可依据你的点击频率调。

除此之外，用户已确认的口径全部固化在本文件；项目已按本文件进入实现，实际落地与验收见 [实现与验收说明](IMPLEMENTATION.md)。
