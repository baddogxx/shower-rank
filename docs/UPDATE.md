# 在线更新（发布者与使用者手册）

本文面向两类读者：

- **发布者**：负责生成签名密钥、准备便携 runtime、构建并托管发布物；
- **使用者 / 运维**：需要给客户端配置更新源、排查更新失败、手动回滚，或了解安全边界。

shower-rank 0.3.0 起支持“应用内检查更新 → 下载并验签 → 重启时替换应用文件 → 失败自动回滚”。
整条链路不依赖任何第三方更新框架：发布侧只使用 `cryptography` 与 Python 标准库，客户端只使用
内置的 `bootstrap/` 脚本（Ed25519 验签由 `cryptography` 提供，已随完整包/便携运行时分发）。

> 范围说明：`scripts/`（构建、静态托管、冒烟）与 `tests/` 是**源码仓库里的开发/发布工具**，
> 不会进入 `app-*.zip`、`shower-rank-v*-lite.zip`，也不会进入 `shower-rank-v*.zip` 的
> `shower-rank/` 目录。使用者只需要 `bootstrap/`、`config/`、`src/`、`docs/` 与启动脚本；
> 发布者从 git 仓库执行构建命令即可。

---

## 1. 设计目标与边界

| 目标 | 做法 |
| --- | --- |
| 完整性、来源可信 | manifest 由 Ed25519 私钥签名；公钥随 `bootstrap/keys/` 分发；app/runtime 先校验 SHA256 与大小再落盘 |
| 不破坏用户数据 | 只替换受管文件（`VERSION`、`src/`、`config/`、`docs/`、`README.md`、`使用说明.txt`）；`data/`、`.venv/`、`data/config/` 永不删除 |
| 出错可恢复 | 替换前保存旧树与数据库备份；新版本预检/启动失败自动回滚；也可用 `updater_cli.py rollback` 手动回滚 |
| 发布侧可自治 | 不依赖厂商服务；manifest 与 zip 放在任意 HTTPS 静态文件托管（OSS/COS/GitHub Releases/自建 nginx 均可） |
| 可审计、可演练 | 冒烟脚本在临时目录起本地 HTTP 源，真实跑 check/stage/apply/rollback，不触碰正式安装 |

**明确不做**：自动降级（更新源版本不高于当前版本时只报告 `up_to_date`）、增量差分、静默后台服务、
远程强制推送、密钥吊销列表。`bootstrap/` 自身（启动器与 updater）**不会**被 app 更新替换；
它们只能通过重新安装完整包升级，这也是 `min_bootstrap` 存在的原因。

---

## 2. 组件与职责

| 文件 | 所在位置 | 作用 |
| --- | --- | --- |
| `bootstrap/launcher.py` | 安装包 | `start.bat` / `启动.bat` 调用的启动器：定位/启动 Streamlit、启动前应用待安装更新、启动失败或预检失败自动回滚、处理“重启并更新”请求 |
| `bootstrap/updater.py` | 安装包 | 更新核心库：读取配置、拉取并验签 manifest、比较版本、下载/校验/解包、事务式应用、回滚 |
| `bootstrap/updater_cli.py` | 安装包 | 无界面操作入口：`check` / `stage` / `status` / `apply` / `rollback` |
| `bootstrap/keys/release-1.pem` | 安装包 + git | **信任根**：当前发布公钥（Ed25519，SubjectPublicKeyInfo PEM）。随 `bootstrap/` 一起分发并纳入版本控制 |
| `bootstrap/VERSION` | 安装包 | 启动器/更新器自身版本，用于判断 `min_bootstrap` 是否满足 |
| `config/update.json` | 安装包 | 随包默认的更新源配置（仓库内默认 `manifest_url` 为空 = 不联网） |
| `.update/installed.json` | 安装包（`full`/`lite` 预置） | 安装基线：版本、bootstrap 版本、runtime id、db schema、随包 `config/` 的哈希 |
| `scripts/build_release.py` | 仅源码仓库 | `init-key` 生成密钥；`build` 生成 app/runtime/full/lite、manifest、签名与 `SHA256SUMS.txt` |
| `scripts/update_server.py` | 仅源码仓库 | 本机只读静态文件服务，用于演练与内网临时演示（无 TLS、无鉴权，不做生产托管） |
| `scripts/update_smoke.py` | 仅源码仓库 | 发布冒烟：产物静态校验 + 本地 HTTP 端到端（full/lite/runtime 替换/篡改/回滚） |

客户端运行时用到的环境变量（`bootstrap/updater.py`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RANKWATCH_HOME` | 自动定位（`launcher.py` 所在安装目录） | 安装根目录；CLI 未传 `--root` 时也读取它 |
| `RANKWATCH_DATA_DIR` | `<root>/data` | 用户数据目录；相对路径相对 `<root>` |
| `RANKWATCH_DB` | `<data_dir>/rankwatch.db` | SQLite 数据库路径 |
| `RANKWATCH_UPDATE_URL` | 未设置 | 覆盖 `manifest_url`，优先级最高 |
| `RANKWATCH_PORT` | `8501` | 启动器默认服务端口（也可用 `--port`） |

---

## 3. 目录布局

### 3.1 源码仓库（`shower-rank/`）

```
shower-rank/
├─ VERSION                     # 应用版本（0.3.0），升级后客户端据此判断当前版本
├─ bootstrap/                  # 启动器、更新器、公钥、bootstrap/VERSION
│  └─ keys/release-1.pem       # 公钥（进 git、进包）
├─ config/                     # 随包默认配置（settings/boards/taxonomy/update）
├─ src/rankwatch/              # 应用源码
├─ docs/                       # 文档（UPDATE.md 等）
├─ README.md / 使用说明.txt
├─ start.bat / 启动.bat
├─ scripts/                    # 仅仓库：build_release.py / update_server.py / update_smoke.py
├─ tests/                      # 仅仓库
├─ .runtime/                   # 仅本机：便携 Python runtime（不进 git，进 full 包与 runtime zip）
├─ .venv/                      # 仅本机：开发/构建环境（不进任何包）
└─ .update/                    # 仅本机运行期产生：状态、待安装包、回滚快照、日志
```

### 3.2 发布输出（默认 `../release/`，即 `D:\deepseek-harness\default-workspace\release\`）

```
release/
├─ shower-rank-v0.3.0.zip          # 完整包：顶层 shower-rank/，含 .runtime 与预置 .update/installed.json
├─ shower-rank-v0.3.0-lite.zip     # 轻量包：不含 .runtime，使用系统 Python 3.11+
├─ SHA256SUMS.txt                  # 以下所有发布文件的 SHA256 汇总（GNU sha256sum 格式，路径相对 release/）
└─ update/
   └─ stable/                      # 更新源目录，整目录作为静态站点 /update/stable/ 托管
      ├─ manifest.json
      ├─ manifest.json.sig
      ├─ app-0.3.0.zip             # 仅应用文件：VERSION、src/rankwatch、docs、config、README、使用说明
      ├─ runtime-win-py312.10-r1.zip   # .runtime 整目录（含 runtime.json）
      └─ （runtime zip 文件名由 .runtime/runtime.json 的 id 决定）
```

`SHA256SUMS.txt` 列出 `update/stable/` 下所有文件与 full/lite 包，例如：

```
90eecee7...  update/stable/app-0.3.0.zip
59d96d70...  update/stable/runtime-win-py312.10-r1.zip
...          update/stable/manifest.json
...          update/stable/manifest.json.sig
...          shower-rank-v0.3.0.zip
...          shower-rank-v0.3.0-lite.zip
```

在 Linux/macOS 上可 `cd release && sha256sum -c SHA256SUMS.txt`；Windows 上可用
`scripts/update_smoke.py` 或 `Get-FileHash` 逐项核对（注意 `SHA256SUMS.txt` 使用 POSIX 相对路径）。

### 3.3 安装目录（解压完整包或轻量包后）

```
shower-rank/
├─ VERSION
├─ bootstrap/                  # launcher.py / updater.py / updater_cli.py / keys/ / VERSION
├─ config/                     # 受管默认配置（升级时会替换）
├─ docs/  README.md  使用说明.txt  start.bat  启动.bat
├─ src/rankwatch/
├─ .runtime/                   # 仅完整包：便携 Python 3.12 + 依赖（含 cryptography）
├─ .update/
│  ├─ installed.json           # 安装基线（full/lite 预置，运行时更新）
│  ├─ state.json               # 最近检查/下载/应用结果
│  ├─ pending.json             # 已暂存待安装的更新（下载成功后出现）
│  ├─ restart.request          # 页面触发“重启并更新”时写下的请求
│  ├─ launcher.log             # 启动器日志
│  ├─ downloads/<version>/     # 下载临时文件（成功后清理）
│  ├─ staging/<version>/       # 解包后的待安装文件（apply 成功后清理）
│  └─ rollback/                # previous/（旧树）、failed_new/、meta.json
└─ data/                       # 用户数据：数据库、data/config/、data/backups/、报告/日志；升级永不删除
```

---

## 4. 更新协议与文件格式

### 4.1 更新源布局与 URL 规则

更新源是一个纯静态目录，`manifest_url` 指向其中的 `manifest.json`，例如：

```
https://updates.example.com/shower-rank/update/stable/manifest.json
```

- 签名文件地址固定为 `manifest_url + ".sig"`（即同目录 `manifest.json.sig`）。
- `app.file` 与 `runtime.file` 是相对 manifest 同目录的文件名（只允许 `[A-Za-z0-9][A-Za-z0-9._-]*`），
  客户端用 `urljoin(manifest_url, file)` 解析为下载地址。
- `manifest_url` **必须是 `https://`**；仅当主机为回环地址（`127.0.0.1`、`localhost`、`::1`）时允许
  `http://`，供本机演练使用。重定向后的最终地址同样会重新校验。
- 无需鉴权、Cookie、Range 或 CORS；客户端只发 GET。建议对 `manifest.json`、`manifest.json.sig`
  返回 `Cache-Control: no-store`（或极短缓存），zip 文件名含版本/运行时 id，可设长期缓存。

### 4.2 `manifest.json`

UTF-8 JSON（无 BOM）。当前 schema=1，示例（字段顺序即实际输出顺序）：

```json
{
  "schema": 1,
  "product": "shower-rank",
  "channel": "stable",
  "version": "0.3.0",
  "published_at": "2026-12-23T01:59:29Z",
  "notes": "shower-rank 0.3.0 发布。",
  "key_id": "release-1",
  "min_bootstrap": "0.3.0",
  "db_schema": 1,
  "app": {
    "file": "app-0.3.0.zip",
    "sha256": "90eecee7...（64 位小写 hex）",
    "size": 152523
  },
  "runtime": {
    "id": "win-py312.10-r1",
    "file": "runtime-win-py312.10-r1.zip",
    "sha256": "59d96d70...（64 位小写 hex）",
    "size": 113903402
  }
}
```

| 字段 | 约束 / 语义 |
| --- | --- |
| `schema` | 必须为 `1`（`MANIFEST_SCHEMA`） |
| `product` | 必须为 `shower-rank` |
| `channel` | 必须与客户端本地配置的 `channel` 一致，否则报“更新源频道不匹配” |
| `version` | 语义化版本 `X.Y.Z`；必须高于当前 `VERSION` 才会提示更新 |
| `published_at` | UTC ISO8601（`...Z`） |
| `notes` | 更新说明，展示在软件更新面板；空串合法 |
| `key_id` | 客户端按 `<keys_dir>/<key_id>.pem` 查找公钥；默认 `release-1` |
| `min_bootstrap` | 客户端 `bootstrap/VERSION` 低于该值时，判定需要下载完整安装包（`requires_full_package`） |
| `db_schema` | 更新包支持的数据库 schema；客户端当前 DB `user_version` 大于它时**拒绝**（防旧代码打开新库） |
| `app` | 应用包：文件名、大小（字节）、SHA256 |
| `runtime` | 运行时包：`id` 必须等于 zip 内 `.runtime/runtime.json` 的 `id`；`file/sha256/size` 必填 |

manifest 最大 2 MB，签名文件最大 16 KB；大小、哈希、版本号格式等任何一项不合法都会整包拒绝。

### 4.3 `manifest.json.sig`

对 **`manifest.json` 的原始字节**（逐字节，不重新序列化）做 Ed25519 签名，输出单行 Base64（64 字节签名
→ 88 字符 Base64，文件 89 字节含换行）。验签使用 `bootstrap/keys/<key_id>.pem`。

客户端先下载 manifest 与 sig，再验签，验签通过后才解析 JSON；验签失败不会触发任何下载或文件改动，
状态记为 `error`（例如“清单签名校验失败”），并保留上一次成功的状态字段。

### 4.4 各 zip 的内容与结构

所有 zip 均由 `scripts/build_release.py` 用 Python `zipfile` 生成：UTF-8 文件名（中文 `使用说明.txt`、
`启动.bat` 正常），ZIP_DEFLATED，跳过 `__pycache__`、`.pytest_cache`、`.mypy_cache`、`.ruff_cache`、
`.ipynb_checkpoints`、`*.pyc/*.pyo`、`*.log/*.tmp/*.bak`、`*.tmp`、`~` 等缓存/垃圾文件；写入使用
`.tmp` 临时文件 + `os.replace` 原子落盘。

| 产物 | 顶层结构 | 内容 |
| --- | --- | --- |
| `app-<version>.zip` | 无顶层目录（直接 `VERSION`、`src/`、`config/`、`docs/`、`README.md`、`使用说明.txt`） | 白名单收集：`VERSION`、`README.md`、`使用说明.txt`、`config/*.yaml`（含 `settings.yaml`、`boards.yaml`、`taxonomy.yaml`）、`config/update.json`、`src/rankwatch/**/*.py`、`docs/` 下文档（含本文件）。**不含** tests、scripts、bootstrap、.runtime、.venv、data、.update、release |
| `runtime-<id>.zip` | `.runtime/` | 便携运行时整目录：`python/python.exe`、`Lib/site-packages`（含 `cryptography`）、`runtime.json` 等。打包时额外跳过 `__pycache__/` 与 streamlit 自带的 `.agents/`（技能文档，非运行必需，且其深层路径接近 Windows MAX_PATH）；runtime zip 与 full 包内的 `.runtime` 使用同一排除集合，文件集完全一致 |
| `shower-rank-v<version>.zip`（full） | `shower-rank/` | 完整安装：payload（`VERSION`、`bootstrap/`、`config/`、`src/`、`docs/`、`README.md`、`使用说明.txt`、`start.bat`、`启动.bat`、`pyproject.toml`、`requirements.txt`、`.gitignore`、`.gitattributes`）+ `.runtime/` + 预置 `.update/installed.json` |
| `shower-rank-v<version>-lite.zip` | `shower-rank/` | 同上，但**不含** `.runtime/`；需系统已有 Python 3.11+ 与依赖。仍含启动物与预置 `.update/installed.json` |

**打包排除项**（full/lite 与 app 均强制）：`.git/`、`.venv/`、`.runtime/` 之外的运行数据、`data/`、`.update/`（仅全包预置的 `installed.json` 除外）、`release/`、`release-keys/`、任何私钥
（`*.key`、`*.pem` 中只有 `bootstrap/keys/` 公钥被保留）、缓存目录、日志/备份/临时文件、开发脚本与测试。
发布冒烟会逐项验证 full/lite 中不存在 `release-keys`、`.git`、`.venv`、`data/`、`.update/` 运行数据、`release/`，
并确认 `.update/installed.json` 存在且版本/`config_hashes` 正确。

### 4.5 `.runtime/runtime.json`

```json
{
  "id": "win-py312.10-r1",
  "python": "3.12.10",
  "architecture": "amd64"
}
```

- `id`：运行时标识，只允许 `[A-Za-z0-9._-]+`，决定 `runtime-<id>.zip` 文件名与 manifest 的 `runtime.id`。
  只要运行时内容或依赖发生实质变化，就应升级 `id`（例如 `win-py312.10-r2`），客户端才会整目录替换。
- `python`：展示/记录用的 Python 版本；`architecture`：目标架构（当前仅 `amd64` Windows）。
- 构建时会检查 `.runtime/python/python.exe` 存在，并把 `runtime.json` 一并打入 runtime zip。

### 4.6 `.update/installed.json`

full/lite 包内预置；应用更新时也会按同样结构写入：

```json
{
  "schema": 1,
  "version": "0.3.0",
  "bootstrap_version": "0.3.0",
  "runtime_id": "win-py312.10-r1",
  "db_schema": 1,
  "config_hashes": {
    "config/settings.yaml": "…",
    "config/boards.yaml": "…",
    "config/taxonomy.yaml": "…",
    "config/update.json": "…"
  },
  "installed_at": "2026-12-23T01:59:28Z"
}
```

- `config_hashes` 是构建时源码 `config/` 顶层 `*.yaml` / `*.yml` / `*.json` 的 SHA256，用于识别
  “用户是否改过随包配置”。
- 老版本安装若没有 `.update/installed.json`，启动器会调用 `ensure_installed_state()` 以当前 `VERSION`、
  `bootstrap/VERSION`、`.runtime/runtime.json` 与当前 `config/` 现算一份基线（`installed_at` 为当时时间）。
- `previous_version` 仅在更新成功后由 updater 追加。

---

## 5. 签名与信任链

- 算法：**Ed25519**（`cryptography`）。私钥 PKCS#8 PEM；公钥 SubjectPublicKeyInfo PEM。
- 签名对象：`manifest.json` 的磁盘原始字节。`manifest.json.sig` = Base64(签名) + 换行。
- 客户端信任根：`<root>/bootstrap/keys/<key_id>.pem`（`updater_cli.py` 可用 `--keys-dir` 指定目录）。
  公钥随安装包分发、提交在 git 中；私钥**只**保存在仓库外的 `release-keys/release-1.key`，绝不进
  git、zip、`release/` 或任何构建缓存。
- 校验顺序（任何一步失败都立即终止，不改动安装）：
  1. manifest 下载成功且不超过 2 MB，`manifest_url` 合法；
  2. 读取 `<keys_dir>/<key_id>.pem`，对原始 manifest 字节验签（失败 → `SignatureError`）；
  3. `validate_manifest` 校验 schema/product/channel/版本/文件名/哈希长度/大小上限等结构约束；
  4. 校验 `channel` 与本地配置一致；
  5. 比较版本、bootstrap、runtime、db schema，决定是否可更新；
  6. 下载 app（及需要时的 runtime）到 `.update/downloads/<version>/` 的 `.part` 临时文件，边下边算 SHA256，
     校验大小与哈希后才重命名；网络失败重试 2 次（连接/读取超时：manifest 5s、产物 45s）；
  7. 解压到 `.update/staging/<version>/` 并校验：app 包顶层白名单、必需文件（`VERSION`、`src/rankwatch`、
     `config`、`docs`、`README.md`、`使用说明.txt`）、**app 内 `VERSION` 必须等于 manifest.version**、
     zip 条目数 ≤ 60000、解压后总大小 ≤ 2 GB、不存在绝对路径/`..`/符号链接/重复条目；
     runtime 包校验 `.runtime/python/python.exe` 与 `runtime.json.id` 与 manifest 一致；
  8. 写 `pending.json` 并把状态记为 `staged`。

> 当前不校验代码签名（Windows Authenticode）；完整性/来源由 Ed25519 manifest 签名 + SHA256 保证。

---

## 6. 初次生成密钥

在 `shower-rank/` 仓库根目录执行一次（仅首次）：

```powershell
.venv\Scripts\python.exe scripts\build_release.py init-key
```

默认：`--key-id release-1`，私钥写到 `<workspace>/release-keys/release-1.key`（即仓库父目录的
`release-keys/`，本机为 `D:\deepseek-harness\default-workspace\release-keys\release-1.key`），公钥写到
`bootstrap/keys/release-1.pem`。也可显式指定：

```powershell
.venv\Scripts\python.exe scripts\build_release.py init-key `
  --key-id release-1 `
  --private-key D:\deepseek-harness\default-workspace\release-keys\release-1.key `
  --public-key D:\deepseek-harness\default-workspace\shower-rank\bootstrap\keys\release-1.pem
```

行为与安全约束：

- 使用 `os.open(..., O_CREAT | O_EXCL, 0o600)` / `"xb"` 独占创建，**已存在任一文件即拒绝并报错**，不会覆盖；
- 拒绝把私钥放在项目根目录内或 `--out-dir` 内；
- 生成后立即自检：用公钥验证私钥对测试串的签名，并打印公钥 PEM；
- 公钥 `bootstrap/keys/release-1.pem` 需要提交 git 并随后续安装包分发；**私钥不要 `git add`、不要复制进
  项目或 `release/`、不要上传到网盘/对象存储/聊天工具**。将私钥离线备份（密码管理器/加密 U 盘）。
- 密钥已经存在时（例如 0.3.0 首次发布生成），后续构建不要再运行 `init-key`，直接 `build`。

---

## 7. 构建与发布

### 7.1 前置环境

- Windows 10/11 x64，源码仓库已安装开发依赖：`.venv\Scripts\python.exe -m pip install -r requirements.txt`
  （含 `cryptography`，用于构建签名与校验）。
- 发布私钥存在于仓库外（默认 `..\release-keys\release-1.key`），且与 `bootstrap/keys/release-1.pem` 配对；
  构建会校验公私钥匹配，不匹配直接失败。
- 仓库根 `VERSION` 为本次发布版本（如 `0.3.0`）；`bootstrap/VERSION` 为启动器版本。

### 7.2 准备便携 runtime（`.runtime/`）

`.runtime/` 不进 git，但构建 runtime zip 与 full 包时需要。0.3.0 的做法是从上一版（0.2.0）完整包中提取
已有的便携运行时，再追加新依赖 `cryptography`：

```powershell
# 在 shower-rank 根目录；用 Python zipfile 解压，避免 shell 解压对中文/长路径的问题
.venv\Scripts\python.exe -c @"
import zipfile, pathlib, shutil
src = pathlib.Path(r'..\release\shower-rank-v0.2.0.zip')
dst = pathlib.Path('.runtime')
dst.mkdir(exist_ok=True)
with zipfile.ZipFile(src) as z:
    for info in z.infolist():
        name = info.filename
        marker = '.runtime/'
        i = name.find(marker)
        if i < 0 or info.is_dir():
            continue
        rel = name[i + len(marker):]
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with z.open(info) as s, open(target, 'wb') as d:
            shutil.copyfileobj(s, d, 1024 * 1024)
print('extracted', sum(1 for _ in dst.rglob('*')))
"@

# 在便携 runtime 中补装在线更新验签所需的 cryptography（勿删除已有依赖）
.venv\Scripts\python.exe -m pip install --target .runtime\Lib\site-packages cryptography

# 写入（或确认）运行时元数据
@'
{
  "id": "win-py312.10-r1",
  "python": "3.12.10",
  "architecture": "amd64"
}
'@ | Set-Content -Encoding UTF8 .runtime\runtime.json
```

注意：

- 用 `pip install --target .runtime\Lib\site-packages`，不要动 `.venv`，也不要删除 `.runtime` 已有包；
- `cryptography` 需同时装进 `.venv`（构建、冒烟用）与 `.runtime`（客户端验签用）；
- `runtime.json` 的 `id` 一旦变更，客户端会把新 runtime 整目录替换 `.runtime`（`needs_runtime=True`）；
  只改 `python`/`architecture` 展示字段不改 `id` 则不会触发 runtime 下载；
- 自检：`.runtime\python\python.exe -c "import cryptography, streamlit; print(cryptography.__version__)"`。

### 7.3 构建命令

```powershell
# 在 shower-rank 根目录；默认读取 VERSION，输出到 ..\release
.venv\Scripts\python.exe scripts\build_release.py build

# 或显式指定（正式发布推荐）
.venv\Scripts\python.exe scripts\build_release.py build `
  --version 0.3.0 `
  --notes "shower-rank 0.3.0：新增在线更新（签名校验、自动回滚、软件更新面板）" `
  --out-dir ..\release

# 只更新 app/runtime/manifest（不重打 full/lite）
.venv\Scripts\python.exe scripts\build_release.py build --skip-full --skip-lite

# 常用选项
#   --root <dir>            源码根（默认仓库根）
#   --runtime-dir <dir>     便携 runtime 目录（默认 .runtime）
#   --out-dir <dir>         发布输出目录（默认 <仓库父目录>/release）
#   --channel stable        更新频道（manifest.channel）
#   --notes / --notes-file  更新说明
#   --published-at <UTC>    覆盖发布时间（默认当前 UTC）
#   --key-id release-1      签名密钥 id（默认 release-1，对应 bootstrap/keys/release-1.pem）
#   --min-bootstrap 0.3.0   低于它的 bootstrap 必须下载完整包
#   --db-schema 1           更新包支持的数据库 schema 版本
#   --private-key / --public-key
```

构建流程：校验公私钥配对与输出目录约束 → 校验 runtime 元数据 → 原子写入
`update/<channel>/app-<version>.zip` → `runtime-<id>.zip` → `shower-rank-v<version>.zip`（full）→
`shower-rank-v<version>-lite.zip` → `manifest.json` + `manifest.json.sig` → 重新从磁盘读回 manifest/sig
用公钥验签并核对哈希 → 生成 `SHA256SUMS.txt`。

**版本一致性（重要）**：`app-*.zip` 内的 `VERSION` 取自源码根 `VERSION`，而 updater 在暂存时会强制
“app 内 `VERSION` == manifest.version”。因此 `--version` 必须与源码 `VERSION` 一致，否则构建在预检阶段
直接报错并提示原因。做下一个版本（例如 0.3.1 验收源）时，请先把源码副本的 `VERSION` 改为目标版本再构建，
不要用 `--version` 强行覆盖。正式发布前也请把 `VERSION` 提交到 git。

**构建输出示例（0.3.0）**：

```
[1/4] app zip     : app-0.3.0.zip  ...
[2/4] runtime zip : runtime-win-py312.10-r1.zip  ...
[3/4] full zip    : shower-rank-v0.3.0.zip  ...
[3/4] lite zip    : shower-rank-v0.3.0-lite.zip  ...
[4/4] manifest    : manifest.json / manifest.json.sig ...（验签通过）
[5/5] SHA256SUMS  : ...
```

构建只清理“本次版本”的旧产物（同名 app/runtime/manifest/sig/full/lite），不会删除其它版本（如
`shower-rank-v0.2.0.zip`）。可用 `--out-dir` 指向独立目录（如 `..\release\acceptance-0.3.1`）生成验收源，
不覆盖正式 `update/stable/`。

### 7.4 托管 `release/update/stable/`

将 `release/update/stable/` 整目录上传到一个**支持 HTTPS 的静态文件托管**，使 manifest 的公开地址形如
`https://<host>/<prefix>/update/stable/manifest.json`。任意方案均可：

- **对象存储 + CDN**：阿里云 OSS / 腾讯云 COS / AWS S3 / Cloudflare R2 等，开启静态网站或直接用对象 URL；
- **GitHub Releases / Pages**：把 update 目录提交到发布分支或用 Pages 托管；大 zip 可放 Releases 资产，
  但 manifest 内的 `app.file` / `runtime.file` 是相对 manifest 的文件名，若放 Releases 需自行保证最终
  “同目录文件名”可访问（或用带重写的 CDN/网关），否则直接放同一个静态目录更简单；
- **自建 nginx / Caddy / 公司内网静态服务器**：`root` 指向 `update/`，确保 `stable/manifest.json` 可访问。

发布顺序（避免客户端读到新清单却下载到旧/缺文件）：

1. 上传 `app-<version>.zip`、`runtime-<id>.zip`（以及 `full`/`lite` 到下载页或 Release）；
2. 上传 `manifest.json.sig`；
3. 最后上传 `manifest.json`（清单切换即“发布生效”）；
4. 抽检 `https://.../update/stable/manifest.json` 与 `.sig` 字节与本地一致；发布页附 `SHA256SUMS.txt`。

建议：`manifest.json` / `.sig` 设 `Cache-Control: no-store` 或 `max-age=0, must-revalidate`；zip 设长缓存
（文件名带版本/id，不覆盖旧文件）。HTTP 重定向最终须为 HTTPS。旧版本 zip 至少保留一份，便于回退与用户重装。

**更新源回退**：要撤回某次发布，把上一版 `manifest.json` + `.sig` 重新上传即可（或把 `manifest_url` 指向
上一版目录）。由于客户端不会降级（`manifest.version <= 当前 VERSION` → `up_to_date`），更新源回退只阻止
**尚未更新**的客户端拿到新版本；已经升级的客户端需要本地 `rollback` 或安装旧版完整包。

---

## 8. 客户端配置

`config/update.json`（随包默认）字段：

```json
{
  "schema": 1,
  "manifest_url": "",
  "channel": "stable",
  "auto_check": true
}
```

- `manifest_url`：更新清单地址。仓库默认留空（`""`）→ 客户端状态 `not_configured`，不联网、不报错。
- `channel`：必须与 manifest 的 `channel` 一致（默认 `stable`）。
- `auto_check`：启动时是否自动检查并**自动应用仅应用层（app-only）更新**；`false` 时只允许手动检查/下载。

配置叠加顺序（后者覆盖前者，仅覆盖上述四个键）：

1. 安装根 `config/update.json`（随包默认，受管；升级时会被新包版本替换）；
2. 用户配置 `<data_dir>/config/update.json`（默认 `data/config/update.json`，升级保留）；
3. 环境变量 `RANKWATCH_UPDATE_URL`（仅覆盖 `manifest_url`）。

三种配置方式：

- **发布版内置**：发布前把正式 `manifest_url` 写进仓库 `config/update.json` 再构建（它属于受管配置，会随
  app 更新一起下发；`installed.json.config_hashes` 会记录其哈希）。
- **用户/运维配置（推荐，不改包）**：安装后写 `data/config/update.json`，例如
  `{"manifest_url": "https://updates.example.com/shower-rank/update/stable/manifest.json"}`；
  升级不会覆盖，且优先级高于随包配置。
- **临时覆盖**：启动前设置 `RANKWATCH_UPDATE_URL=https://.../manifest.json`。

注意：`data/config/` 下的其他文件也参与应用配置（`settings.yaml` 深合并、`taxonomy.yaml` 整体替代）；
`boards.yaml` 当前仍只从根 `config/` 读取，`data/config/boards.yaml` 只被保留、不被加载。详见
`README.md` 的“配置”章节。

---

## 9. 客户端更新流程

### 9.1 启动器（`start.bat` → `bootstrap/launcher.py`）

1. 读取 `RANKWATCH_HOME`（默认自身目录），确保 `.update/installed.json` 存在（缺失则现算基线）；
2. 若未传 `--no-update`：调用 `prepare_startup_update()`：
   - 已有 `pending.json`：若目标版本不高于当前 `VERSION` → 丢弃；否则直接 `apply_staged()` 应用（无需联网，
     来源记为 `pending`）；
   - 没有 pending 且配置了 `manifest_url` 且 `auto_check=true`：`perform_check()`；
     - `available` 且 `needs_runtime=False` → 自动 `stage_update()` + `apply_staged()`（来源 `auto`）；
     - `available` 且 `needs_runtime=True` → **不自动下载 100+MB 运行时**，记为 `manual_required`，等用户在
       界面点击“下载并更新”或手动执行 CLI；
     - `requires_full_package`（bootstrap 过旧、或需要新 runtime 但清单未提供）→ 不自动更新，提示到发布页
       下载完整安装包；
     - `error` / 网络不可用 → 记日志、继续启动旧版，不阻塞使用；
3. 若刚应用了更新：`_preflight_after_apply()` 做新版本预检（超时 180s）；失败则自动
   `rollback(reason="新版本预检失败：…")` 并启动回滚后的旧版；
4. 启动 Streamlit（默认 `127.0.0.1:8501`，等待健康检查，超时 50s）；若启动失败且本次是刚应用的新版本，
   自动回滚（`reason="新版本启动失败（健康检查未通过）"`）并重启旧版；
5. 运行期间每 0.4s 轮询 `.update/restart.request`：“重启并更新”由页面写入请求，启动器先停子进程，回到
   第 2 步应用 pending 后重启；`launcher.log` 在 `.update/launcher.log`。

启动参数：`--no-browser`（不自动开浏览器）、`--no-update`（本次跳过启动更新）、`--check-only`（只执行检查、
打印 JSON 后退出，不启动应用）、`--port <n>`。

### 9.2 应用界面与 CLI

- 应用界面「数据与设置 → 软件更新」：检查更新、查看说明与大小、下载/暂存、安装（“重启并更新”）、回滚。
  正在刷新数据时不能重启（`worker_alive` 检测 SQLite 中 `worker_pid`）；请等本轮结束或关闭后重新
  `start.bat`，启动器会自动应用已暂存的更新。
- 无界面 / 排障时用 `bootstrap/updater_cli.py`（在安装根目录执行；Windows 上用便携 Python
  `.runtime\python\python.exe` 或 `.venv\Scripts\python.exe`）：

```powershell
# 全局 --root 放在子命令前；默认自动定位安装根或读 RANKWATCH_HOME
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank check --manifest-url https://updates.example.com/shower-rank/update/stable/manifest.json --json
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank status
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank stage
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank apply     # 请先停掉应用
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank rollback --reason "手动回滚"
```

`check` / `stage` 支持 `--json`、`--manifest-url`、`--keys-dir`、`--timeout`；`apply` 在刷新 worker 存活时
会被拒绝（`ApplyBlocked`）；`rollback` 用于手动回滚最近一次成功应用（有快照时）。

### 9.3 状态与判定

`.update/state.json` 关键字段：`state`（`not_configured` / `up_to_date` / `available` / `requires_full_package` /
`error` / `staged` / `applied` / `rolled_back` 等）、`last_checked_at`、`last_check_ok`、`last_error`、
`current_version`、`latest_version`、`latest_notes`、`update_available`、`app_size`、`runtime_size`、
`needs_runtime`、`requires_full_package`、`download{status,percent,message,error}`、
`last_apply{ok,rolled_back,version,error,at}`。

判定规则（`_check_manifest`）：

| 条件 | 结果 |
| --- | --- |
| `manifest.version <= 当前 VERSION`（语义化版本比较） | `up_to_date`，不更新、不降级 |
| 当前数据库 `user_version > manifest.db_schema` | 拒绝，`error`（防旧代码打开新库；需装更新完整包或恢复旧备份） |
| `bootstrap/VERSION < min_bootstrap` | `requires_full_package`（`update_available=True, available=False`） |
| 已装 `.runtime` 且 `runtime.json.id != manifest.runtime.id`，且 manifest 未提供 runtime 文件 | `requires_full_package` |
| 已装 `.runtime` 且 `runtime.id` 不同（manifest 提供了 runtime zip） | `available`，`needs_runtime=True` → 下载 app + runtime，整目录替换 `.runtime` |
| 已装 `.runtime` 且 `runtime.id` 相同 | `available`，`needs_runtime=False` → 只下载 app，`.runtime` 不动 |
| 无 `.runtime`（lite 安装） | `available`，`needs_runtime=False` → 只更新 app，不产生 `.runtime` |

### 9.4 应用（apply）事务与故障回滚

`apply_staged()` 在启动器停止应用后（或 CLI `apply` 且无刷新 worker 时）执行：

1. 校验 `pending.json` 及暂存树（app `VERSION` 与清单一致；runtime id 一致）；确认目标版本高于当前版本；
2. 检查数据库 schema 与磁盘空间（至少 `db_size + 8MB` 可用）；空间不足直接拒绝；
3. **配置保留**：遍历 `installed.json.config_hashes`，若当前 `config/<name>` 的哈希与基线不同（用户改过），
   先复制到 `<data_dir>/config/<name>`（若该处已有不同内容，旧文件备份到 `data/config/.backup/<name>.<时间戳>`）；
   未改过的配置不迁移，直接随新包更新。`data/config/` 的覆盖语义见第 8 节；
4. 若 `当前 DB user_version < manifest.db_schema` 且数据库存在：用 SQLite backup API 备份到
   `data/backups/pre-update-<旧>-to-<新>-<时间戳>.db`（回滚时恢复，并清除 `-wal`/`-shm`）；
5. 在 `.update/rollback/` 写入 `meta.json`（旧 `installed`、旧版本、新版本、是否移动 runtime、DB 备份路径、
   已迁移配置）；清空旧快照；
6. 将受管条目（`VERSION`、`src`、`config`、`docs`、`README.md`、`使用说明.txt`）整体 `os.replace` 到
   `.update/rollback/previous/`；若需替换 runtime，也移动旧 `.runtime`；再把暂存的新条目换入安装根；
   **不触碰** `data/`、`.venv/`、`bootstrap/`、`.update/`（除受管文件与状态）。
7. 写入新的 `.update/installed.json`（含旧版本 `previous_version` 与当前 `config_hashes`）；
8. 任意一步抛异常：立即用旧快照恢复（同回滚流程），状态 `rolled_back`，`last_apply.ok=false`；
9. 成功后清空 `pending`，清理 `staging/<version>`、`downloads/<version>`，返回
   `{ok, version, previous_version, needs_runtime, migrated_config, db_backup, rollback_available}`。

自动回滚发生在：apply 内部失败、新版本预检失败、新版本启动健康检查失败（均由 `launcher.py` 触发，
原因写入 `last_apply.error` 与 `launcher.log`）。失败的新版本文件留在 `.update/rollback/failed_new/`
可供排查；旧 `.runtime` 若被替换也会恢复。

---

## 10. 回滚与手动恢复

### 10.1 命令行回滚

确认应用已完全退出（无 Streamlit、无刷新 worker）后：

```powershell
.venv\Scripts\python.exe bootstrap\updater_cli.py --root D:\path\to\shower-rank rollback --reason "手动回滚"
```

回滚会把当前受管文件移到 `.update/rollback/failed_new/`，从 `.update/rollback/previous/` 恢复旧版本
（含旧 `.runtime`，若更新时替换过），恢复 DB 备份（若有），写回旧 `installed.json`，状态置为
`rolled_back`，`last_apply.rolled_back=true`。没有快照时会报“没有可用的回滚快照”。

快照只保留**最近一次**成功更新；再次成功更新会覆盖 `.update/rollback/`。没有快照时只能重新解压旧版
完整包到新目录并把 `data/` 复制过去（不要覆盖 `data/`）。

### 10.2 手动恢复步骤（没有可用快照 / 客户端无法启动）

1. 关闭应用和所有 Python 进程；备份整个安装目录（尤其 `data/`）；
2. 查看 `.update/launcher.log`、`.update/state.json` 的 `last_error` / `last_apply`、`.update/rollback/meta.json`；
3. 若 `.update/rollback/previous/` 与 `meta.json` 存在，可先尝试第 10.1 节 CLI 回滚；
4. 否则：下载旧版 `shower-rank-v<旧版本>.zip` 解压到一个**新目录**，把原安装目录的 `data/` 整个复制到新目录
   （`data/config/` 中的用户配置随 `data/` 保留），用新目录的 `start.bat` / `启动.bat` 启动；
5. 若数据库 schema 已被新版本升级、旧代码拒绝/异常，可把 `data/backups/pre-update-*.db` 复制回
   `data/rankwatch.db`（先删除 `-wal`/`-shm`），或保留新版本排查；
6. 恢复后可在界面再次检查更新，或用 `updater_cli.py check --json` 确认状态；把 `launcher.log` 与
   `state.json` 提供给发布者定位问题。

---

## 11. 密钥保管与轮换限制

- **私钥位置**：默认 `..\release-keys\release-1.key`（仓库外）。`build_release.py` 拒绝使用位于仓库内或
  输出目录内的私钥；该路径不应被任何同步盘、git 仓库或备份脚本自动上传。建议离线加密备份，并限制
  文件权限（Windows 可用 `icacls` 仅授权发布账户）。
- **公钥**：`bootstrap/keys/release-1.pem` 提交 git，随每次 full/lite 安装包分发；`app-*.zip` 不含
  `bootstrap/`（bootstrap 不通过 app 更新）。
- **丢失私钥**：无法再签出被现有客户端信任的新更新。旧客户端不会信任任何新密钥，除非用户安装带新公钥
  的新完整包（需通过可信渠道另行分发）。
- **密钥泄露**：持有私钥者可签出被现有客户端接受的任意更新。当前没有吊销/黑名单机制；应立即停止使用
  该密钥、生成新密钥、发布带新公钥与新 `key_id` 的新完整包（`bootstrap/keys/` 内可同时保留旧公钥以兼容
  过渡），并通过可信渠道通知用户重新安装。旧公钥在旧客户端上仍会信任旧签名，无法远程撤销。
- **轮换流程（兼容过渡）**：
  1. 用 `init-key --key-id release-2 --private-key <仓库外>\release-keys\release-2.key --public-key bootstrap/keys/release-2.pem`
     生成新密钥（或手工生成后放入同一 `keys/` 目录）；
  2. 新完整包同时携带 `release-1.pem` 与 `release-2.pem`，把 `bootstrap/VERSION` 升级，并设
     `--min-bootstrap` 为新 bootstrap 版本，强制旧客户端先装完整包；
  3. 用 `--key-id release-2` 签名新 manifest；新客户端按 `manifest.key_id` 选择 `release-2.pem` 验签；
  4. 过渡期结束后才可从新包的 `bootstrap/keys/` 移除旧公钥；旧客户端在未升级前仍按 `release-1` 验签，
     因此不要立刻用 `release-2` 给仍要服务旧客户端的频道签名（需保留一段旧密钥签名或双频道）。
- **轮换限制**：`bootstrap/keys/` 里有哪些公钥，客户端就信任哪些；没有“先信任后生效”的密钥链，也没有
  密钥有效期字段。`key_id` 必须与 `bootstrap/keys/<key_id>.pem` 文件名一致；`min_bootstrap` 仅用于
  强制完整包，不是安全边界。定期（如每年）轮换并妥善归档旧公钥/旧包。
- 构建与发布机应保持干净：不要把私钥复制到仓库、`release/`、zip 或 CI 日志；冒烟脚本会扫描发布目录与
  zip 中是否混入私钥/`release-keys`，发现即失败。

---

## 12. 本地演练

### 12.1 启动本地只读更新源

`scripts/update_server.py` 是仅标准库的静态文件服务，模拟生产静态托管（**无 TLS/鉴权，仅本机或受信内网
临时使用**，不要直接暴露公网）：

```powershell
# 托管整个 update/ 目录 → http://127.0.0.1:8765/stable/manifest.json
.venv\Scripts\python.exe scripts\update_server.py --dir ..\release\update --port 8765

# 仅监听 127.0.0.1（默认）；--port 0 自动选择空闲端口；--quiet 静默访问日志
# 非回环地址需显式 --allow-non-loopback（无 TLS，请仅在受信内网使用）
```

演练时让客户端指向 `http://127.0.0.1:8765/stable/manifest.json`（回环地址允许 HTTP）。可用
`Invoke-WebRequest`/浏览器访问 `/stable/manifest.json` 确认 200。

### 12.2 冒烟脚本（推荐每次发布后运行）

```powershell
# 全量：产物静态校验 + 本地 HTTP 端到端（完整包/lite/运行时替换/配置迁移/篡改验签失败/回滚）
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release

# 只做静态校验（不启动 HTTP/updater）
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release --skip-updater

# 机器可读输出 / 保留临时演练目录
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release --json
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release --keep-temp

# 验收源（release/acceptance-0.3.1 同样含 full/lite 与 update/stable，可直接全量校验；
# 若拿到的是早期只含 update/stable 的验收源，请改用 --allow-missing-packages --skip-updater）
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release\acceptance-0.3.1
```

`update_smoke.py` 做什么：

- **静态校验**：manifest 字段/时间/版本/哈希/大小、Ed25519 签名（用 `bootstrap/keys/release-1.pem`）、
  `SHA256SUMS.txt` 与实际文件一致、`app-*.zip` 与 `runtime-*.zip` 可读且 CRC 正常、顶层结构与必需文件、
  app 内 `VERSION` 与 manifest 一致、full/lite 内 `.update/installed.json` 与 `config_hashes`、full 与 lite
  除 `.runtime` 外一致、`runtime.json` id 与 manifest 一致、禁止项（`release-keys`、`.git`、`.venv`、`data/`、
  `.update/` 运行数据、`release/`、私钥/缓存）未混入、文档与中文文件名存在等；
- **端到端**（默认）：在系统临时目录解压 full/lite 包，构造旧版本（0.2.0）安装，起本地 HTTP 源，调用真实
  `updater_cli.py` 完成：
  1. full 旧安装 → app-only 更新（runtime id 相同，不下载 runtime），用户改过的 config 迁移到
     `data/config/`，`data/` 保留，回滚恢复旧 config；
  2. full 旧安装改掉旧 `.runtime/runtime.json` 的 id → 触发 runtime 整目录替换，更新后用新
     `.runtime/python/python.exe` 验证可 `import cryptography`，再回滚；
  3. lite 旧安装 → 无 `.runtime`，不下载 runtime，更新后仍无 `.runtime`；
  4. 篡改 manifest 一个字节 → 验签失败 `state=error`，不改动安装；
- 退出码：0 全通过；1 有失败；2 参数/前置错误。默认不改 `release/` 与源码树；`--keep-temp` 可保留现场。
  需要当前 Python 已安装 `cryptography`（`.venv` 已装）。

### 12.3 手工端到端演练（0.3.0 → 0.3.1 验收源）

`release/acceptance-0.3.1` 是 0.3.1 验收源，用于验证真实升级路径（0.3.0 → 0.3.1）与 0.3.1 全新安装。它由
`VERSION=0.3.1` 的临时源码副本构建（见 7.3 版本一致性说明；app 内 `VERSION` 必须为 `0.3.1`，不能只改
`--version` 参数），正式 `VERSION=0.3.0` 与 `release/update/stable` 不受影响。验收源同时包含：
`update/stable/`（`app-0.3.1.zip`、`runtime-*.zip`、`manifest*`，供在线更新）与 `release/acceptance-0.3.1/`
下的 `shower-rank-v0.3.1.zip` / `shower-rank-v0.3.1-lite.zip`（已带修复后的 `bootstrap/updater.py` 与
`bootstrap/keys/release-1.pem`，与 0.3.0 相同 `release-1` 公钥；私钥仍只在仓库外）。
> 注意：验收源的 update 源仅用于演练/QA，不要上传到生产更新通道；生产 `release/update/stable` 始终是 0.3.0。

```powershell
# 1) 校验验收源（含 full/lite 与 update/stable，可直接全量静态 + 端到端冒烟）
.venv\Scripts\python.exe scripts\update_smoke.py --release-dir ..\release\acceptance-0.3.1

# 2) 起服务托管验收源的 update 目录（--dir 指向含 stable/ 的那一层）
#    → http://127.0.0.1:8766/stable/manifest.json 即 acceptance-0.3.1/update/stable/manifest.json
.venv\Scripts\python.exe scripts\update_server.py --dir ..\release\acceptance-0.3.1\update --port 8766

# 3) 准备客户端：解压 shower-rank-v0.3.0-lite.zip 到临时目录，写 data/config/update.json
#    {"manifest_url": "http://127.0.0.1:8766/stable/manifest.json"}，然后用隔离的 RANKWATCH_HOME /
#    PYTHONPATH 调 updater_cli 或直接启 launcher 验证：
#       check → available 0.3.1 → stage → apply（0.3.0 → 0.3.1）→ rollback（回到 0.3.0）
#    完整包安装同理（runtime id 相同 → app-only 更新）。
```

手工演练务必在临时目录进行，不要拿正式安装目录试验；完成后停止本地服务、删除临时目录。

---

## 13. 发布检查清单（0.3.0 起每次发布）

- [ ] `VERSION` 已更新为目标版本并提交；`bootstrap/VERSION` 如改动同步提交；
- [ ] 若改动 `cryptography` / 运行时代码 → `.runtime` 已更新并升级 `runtime.json.id`，`.runtime/python/python.exe`
      可 `import cryptography`；
- [ ] 仓库 `config/update.json` 的 `manifest_url` 已按发布策略填写（或确认用户侧配置方式）；`channel` 与托管目录一致；
- [ ] 公钥 `bootstrap/keys/release-1.pem` 正确且与构建私钥配对（构建自动校验）；私钥不在仓库/输出目录内；
- [ ] `build_release.py build` 成功，`manifest.json` 验签通过；`SHA256SUMS.txt` 已生成；
- [ ] `update_smoke.py --release-dir ..\release` 全绿（含端到端）；必要时 `--keep-temp` 排查；
- [ ] 抽检 full/lite 包：解压后 `shower-rank/` 顶层正确、`.runtime` 仅在 full、`.update/installed.json` 存在、
      中文文件名正常、无 `release-keys`/`.git`/`.venv`/`data`/`release`；
- [ ] 按 7.4 顺序上传到 HTTPS 静态源；`curl`/浏览器确认 `manifest.json`、`manifest.json.sig` 与 zip 可访问，
      文件大小/哈希与 `SHA256SUMS.txt` 一致；
- [ ] 保留上一版完整包与 `update/stable/` 备份（回滚与用户重装）；
- [ ] 在临时目录用上一版完整包/轻量包实际走一遍升级、回滚；确认 `data/` 与用户 `data/config/` 未丢；
- [ ] 更新发布说明与下载页（full/lite 大小、SHA256、升级注意事项、已知问题）。

---

## 14. 已知限制与常见问题

- **只支持 Windows x64**：便携 runtime 与启动脚本面向 Windows；lite 包需系统 Python 3.11+ 且装好 `requirements.txt`。
- **无自动降级 / 无增量更新**：每次下载完整 app zip（约 0.19 MB）与必要的 runtime zip（约 113 MB）。
- **bootstrap 不自更新**：`launcher.py`、`updater.py`、`updater_cli.py`、公钥的改动必须通过新的完整包分发；
  `min_bootstrap` 只是让旧客户端提示“需下载完整包”，不会自动替换启动器。
- **manifest 是唯一入口**：没有多镜像/断点续传/CDN 重试策略；网络失败保留旧版并记录 `last_error`，下次启动或
  手动重试。
- **自动更新只限 app-only**：需要新 runtime 的更新不会在启动时静默下载大文件，须用户在界面/CLI 触发；
  `requires_full_package` 时只能装完整包。
- **回滚快照只保留最近一次**；`data/backups/` 的 DB 备份按更新次数累积，可定期清理旧文件。
- **长安装路径**：完整更新的 runtime 会解压到 `.update/staging/` 下的深层目录。`bootstrap/updater.py` 对
  解压、staging 创建/重命名与清理（含 `failed_new`、放弃暂存、回滚清理）统一使用 Windows 扩展长度路径
  （`\\?\` 前缀），解压越界校验仍基于解析后的真实路径；因此安装根较长（例如 `D:\Apps\...\shower-rank`
  较深）时完整更新也可正常解压/安装/回滚。`scripts/update_smoke.py` 清理演练目录时同样使用扩展长度路径。
  runtime 包已排除 streamlit 的 `.agents/` 技能文档与 `__pycache__`，进一步缩短路径；若仍遇到
  `WinError 206`/`WinError 3` 一类路径错误，请把安装目录移到更短的路径（如 `D:\shower-rank`）后重试。
- **数据不随更新删除**：`data/` 永不删除；升级前仍建议备份整个 `data/`（尤其 `rankwatch.db` 与
  `data/config/`）。
- **`data/config/boards.yaml` 当前不生效**：`boards.yaml` 仍只从根 `config/` 读取；用户自定义看板请直接在
  根 `config/boards.yaml` 修改（升级会保留修改过的副本到 `data/config/`，但当前版本不会加载它）。
- **`config/update.json` 是受管文件**：升级时会被新包替换；更新源地址请放 `data/config/update.json` 或
  `RANKWATCH_UPDATE_URL`，以免升级后丢失。
- **时钟**：`published_at` 仅展示/校验格式，不参与版本比较；版本比较只看 `version` 与 `VERSION`。
- 更多排障：`.update/launcher.log`（启动器/自动回滚）、`.update/state.json`（最近检查/下载/应用状态与
  `last_error`）、`updater_cli.py check --json`（当前判定）；发布侧 `update_smoke.py` 会给出具体失败项。
