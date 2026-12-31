# YPCX — 药品情报 Agent

**把医保局申报材料、CDE 说明书、厂家官网和网页资料，变成一份可复核、可追溯的药品结构化记录。**
支持局域网多用户登录、账号权限、操作审计，以及“已在库药品”的增量更新检查。

做医药市场分析最耗时的活，是从医保局申报材料、CDE 说明书和零散的网页里，把同一款药的厂家、
适应症、用法用量、医保支付限制、获批时间抄成一行能用的数据。材料格式不统一，同一款药在不同
年份的目录版本里名称和支付范围还会变——人工做既慢又容易错，错了还很难发现。

YPCX 把这条链路做成流水线：

```text
NMPA / 医保局 / CDE / 厂家官网 / 用药助手 / 医学百科 / 百度百科 / 39药品通 / 兔灵
        ↓
文本层 + 视觉模型抽取 → 规则校验 → 适应症归一 → 医保字典匹配
        ↓
前端内存展示 → 人工点“入库” → SQLite APPROVED → 查询 / 导出
```

## 当前版本亮点

- **局域网多用户**：本机 Windows 跑服务，同一 Wi-Fi 下的电脑用浏览器登录访问
- **账号权限**：管理员 / 普通员工两级；管理员建号、停用、重置密码、强制下线
- **操作审计**：登录、查询、修改、入库、API 异常/欠费、管理员操作都有记录
- **管理员日志页**：今日概览、近 7 天趋势、用户明细、告警、日志筛选
- **无草稿**：查询结果不回写数据库；点“入库”才写 `APPROVED`
- **已在库增量查询**：先返回在库数据，再查 NMPA 新厂家/新产品、原研新适应症
- **全局查询队列 + 浏览器常驻**：多人同时查询不会互相抢浏览器；浏览器启动失败会明确报错，不再当成“没查到”
- **多源补充链**：官网 PDF → CDE → 丁香用药助手 → 医学百科；百度百科只做适应症最后兜底，39 不再提供说明书链接
- **日期校验**：上市时间、批准年份、适应症获批时间、进医保年份互相校验
- **信息架构**：顶部导航为「药品信息」「疾病信息」；旧市场信息模块已下线，仅保留页面与数据备份

## 流程图与架构

**建档流程图 v3（2026-12-31 更新）**：从输入药名、查库、已在库增量检查，到建档、补充说明书、归一、医保、价格、人工入库；原研新适应症补充收敛为 1 路新闻搜索。

![YPCX 药品建档流程图 v3](docs/images/YPCX药品建档流程图_v3.png)

**疾病检索与疾病库流程图（2026-12-31 更新）**：从先查疾病库、命中直达，到多源在线检索、药品申报 PDF 准入、48 字段后处理、疾病分型总览规则、保存展示快照、管理员更新，以及按分型体系生成疾病图谱。

![YPCX 疾病检索与疾病库流程图](docs/images/YPCX疾病检索与疾病库流程图.png)

**系统架构图**：本机 Windows 部署、同一 Wi-Fi 访问、认证/审计边界、查询队列、SQLite/文件存储和外部数据源。

![YPCX 系统架构图](docs/images/YPCX系统架构图.png)

### 界面截图

**药品信息**：按通用名查看药品、审核并入库；顶部仅保留「药品信息」「疾病信息」。

![YPCX 药品信息页](docs/images/YPCX药品信息页.png)

**疾病信息**：疾病检索与疾病库管理，结构化字段、来源链接和展示快照统一展示。

![YPCX 疾病信息页](docs/images/YPCX疾病信息页.png)

**疾病图谱弹窗**：按疾病分型体系生成图谱，支持下载可编辑图谱、人工修改及截图反馈提示。

![YPCX 疾病图谱弹窗](docs/images/YPCX疾病图谱弹窗.png)

## 功能说明

### 查询与建档

1. 输入药名（通用名或已入库药品的商品名；系统只做编码层归一，不自动互转）
2. 先查数据库是否已有 `APPROVED` 数据
   - 不在库：从 NMPA 开始走完整建档流程
   - 已在库：立即返回在库行，再做增量检查
3. NMPA 查境外/境内生产药品，建立厂家、商品名、剂型、规格、批准年份
4. 按通用名查医保局申报材料（PDF/PPT），解析商品名、上市时间、适应症、用法用量；
   注册分类只从 PDF 取，指南只从 PPT 取，避免重复提取
5. 没有材料或字段不完整的行，走说明书补充链
6. 原研/改良型新药按单路查询“商品名或通用名 + 最新获批适应症”检索新闻资料，多源核验后只追加库中没有的新适应症；仿制不自动追加
7. 医保字典匹配，输出适应症进医保时间、医保限制、医保支付价格
8. 兔灵网按“规格 + 厂家”补市场价
9. 人工点“入库”，写入 `APPROVED`

### 已在库药品更新

查询已经在库的药时：

- 先返回在库数据（导出也包含）
- 对照当前 NMPA 列表，库里没有的厂家/产品算新增
- 厂家相同只是新增批准文号/规格时，合并到现有产品规格
- 原研药网搜最新在华获批适应症，库中没有的才新增
- 已入库行不覆盖；新增行返回前端，人工点“入库”才保存
- 查询记录仍会进操作日志

### 无草稿

- 查询结果只在前端内存里，不写 `DRAFT`
- 刷新、关闭页面、重启服务后，未入库的结果就没了
- `POST /drugs/approve-rows` 接收前端当前行，直接写 `APPROVED`
- 原先的“保存待审核”按钮和“药品已在库，是否继续更新”弹窗已去掉

### 全球查询队列与浏览器

- 默认全局同一时间只跑 1 个药的外部查询（`QUERY_GLOBAL_CONCURRENCY`）
- 每个查询进度会显示“排队中”
- Playwright Chromium 为主、Edge 为备用，后端常驻复用
- 浏览器启动失败自动重试一次；仍失败时提示“浏览器失败，请稍后重试”，不继续生成空结果
- 浏览器启动、登录态（`.browser-profile` / `.edge-profile`）只在本机，属于本地运行环境，不入库

### 账号、权限与日志

- 角色：`admin`（管理员）/ `user`（普通员工）
- 管理员可：建号、停用/启用、改角色、重置密码、强制下线、查看日志
- 普通员工可：查询、编辑、入库、导出、查看说明书
- 登录后 Cookie 为 HttpOnly Session；写请求带 CSRF Token；登录失败有限流
- 首次登录强制改密；用户名就是人名，不再单独维护“显示名”
- 审计日志 `audit_logs` 默认保留 180 天，仅管理员可见；支持按日期/用户/动作筛选
- 管理员页面：`/admin.html`

### 日期与价格规则

- 原研：适应症获批时间应早于该适应症进医保年份
- 仿制：上市时间不应晚于该行适应症进医保年份
- 老药（药品上市时间在 2010 年前）不套用这条规则
- 违反规则时该日期留空并写备注
- 价格按“规格 + 厂家”展示，格式如 `（5g/瓶：70元，10g/瓶：140元）`

### 其他规则

- 通用名不自动改写；PDF 中文名/厂家优先，NMPA 不覆盖材料行的值
- 输入框按通用名提示；不在库药品建议用通用名查询（当前前端只做提示，未强制拦截）
- 规格合并展示，同产品同适应症不按规格拆成多行；空厂家也保留建档
- 适应症简称/分型由 think 模型归一，代码里不写死映射字典
- 原研/仿制：PDF 的注册分类优先；没有 PDF 时 NMPA 只看境外最早，不再用境内最早推原研；没有境外记录则走 PDF/PPT/CDE/网搜
- 仿制药与原研适应症一致时保留真实适应症并加备注，不再使用「和原研药一致」占位符
- 说明书链接顺序：官网 PDF → CDE → 丁香；官网 PDF 需通过通用名/商品名/厂家身份校验；
  CDE 说明书下载到本地，系统链接 `/manual/{acceptid}`（需登录）；Excel 导出会写成绝对地址
- 外部来源字段必须留来源 URL；查不到就留空，不编造
- 页面编码层做 Unicode 部首等价归一（`⻙→韦`、`⻢→马` 等），表来自 Unicode 官方数据，不是手写字库

## 数据模型

一条记录 = **一个药品 × 一个适应症**，不是“一个药品一行”。这是刻意的：同一款药的
不同适应症在获批时间、医保状态、用法用量上都不一样，合成一行就再也拆不开。

| 分组 | 字段 | 说明 |
|---|---|---|
| 身份 | `generic_name` / `brand_name` / `manufacturer` | 通用名 / 商品名 / 厂家 |
| 身份 | `origin_region` / `origin_type` / `dosage_form` / `specification` | 国产进口 / 原研仿制 / 剂型 / 规格 |
| 适应症 | `indication_short` | 简称，用于聚合与筛选 |
| 适应症 | `indication_subtype` | 分型，用于实体对齐 |
| 适应症 | `indication_full` | 申报原文全称，保留编号与限定条件 |
| 时间线 | `china_approval_date` | 药品上市时间 |
| 时间线 | `indication_approval_date` / `indication_approval_source` | 该条适应症获批时间 + 来源链接 |
| 时间线 | `drug_insurance_date` / `insurance_status_text` | 药品进医保时间 / 该适应症进·出医保年份 |
| 用法 | `dosage` / `dosage_single` / `frequency` / `route` / `duration` | 原文 + 拆出的单次剂量、频次、途径、疗程 |
| 医保 | `insurance_category` / `insurance_restriction` / `price_insurance` | 甲乙类 / 支付限制 / 医保价 |
| 市场 | `price_market` | 市场价，兔灵网口径 |
| 证据 | `nhsa_pdf_url` / `nhsa_ppt_url` / `guideline_name` / `guideline_recommendation` | 医保局 PDF、PPT、指南 |

账号和日志另用几张表：

- `users`：用户名、密码哈希、角色、启用状态、首次改密标记
- `user_sessions`：会话 token 哈希、CSRF Token、过期时间
- `audit_logs`：用户、动作、资源、药品、批次、IP、修改前后值、请求 ID

### 四个时间点不是一回事

| 时间点 | 含义 | 例子 |
|---|---|---|
| 药品上市时间 | 整个药品**首次**在中国获批，同药所有适应症共用 | 2019-12 |
| 适应症获批时间 | **这一条**适应症获批的时间，同药不同适应症不同 | 围术期 NSCLC：2024-10 |
| 药品进医保时间 | 药品**首次**进入医保目录 | 2021-03-01 |
| 适应症进/出医保 | **这一条**适应症的目录状态，会随年份进出 | 2021 进入 → 2026 退出 |

## 关键设计

**1. 模型只提案，代码来裁决。** LLM 输出全部过 Pydantic 校验；适应症简称/分型也有证据校验。
模型不直接写库，最终由人工点“入库”。

**2. 结论必须能回到原文。** 外部来源保留 URL / 快照；查不到来源的字段留空，不让模型猜。

**3. 已入库值不静默覆盖。** 已在库查询只返回在库行，新增内容单独返回；只有人工点“入库”才写库。

**4. 多用户先过权限，动作全部留痕。** 服务端校验角色和 CSRF；管理员看审计页，普通员工看不到全量日志。

## 架构

```text
同一 Wi-Fi 下的电脑
        │  HTTP(S) + Cookie Session
        ▼
本机 Windows（FastAPI，0.0.0.0:8000）
  认证 / 权限 / 审计 / 查询队列 / 药品 API / 疾病 API / 图谱 API
        ├── Agent 管线：NMPA / 医保局 / CDE / 官网 / 百科 / 39 / 兔灵
        ├── SQLite：drugs / users / user_sessions / audit_logs / usage
        ├── 文件：data/manuals、snapshots、logs、.browser-profile、.edge-profile、.env
        └── Playwright Chromium / Edge（CDP 常驻复用）
                 │ HTTPS / API
                 ▼
        外部数据源、LLM、搜索 API
```

技术栈：FastAPI、SQLAlchemy、SQLite、SSE、Vue 3 / Element Plus、PyMuPDF、Playwright Chromium / Edge CDP。

> 当前部署形态：本机 Windows 服务 + 局域网浏览器访问。后续可以整体迁到服务器，架构不变；
> 浏览器自动化仍建议放在有桌面会话的 Windows 主机上。

## 快速启动（Windows）

```powershell
cd C:\Users\JKT-092\YPCX
$env:PYTHONUTF8='1'

.\venv\Scripts\python.exe scripts\manage_users.py create-admin --username admin --password "至少8位密码"
.\venv\Scripts\python.exe -m playwright install chromium
.\venv\Scripts\python.exe dev_server.py main:app 8000
```

- 默认监听 `0.0.0.0:8000`；只允许本机访问可设置 `YPCX_HOST=127.0.0.1`
- 同一 Wi-Fi 电脑访问：`http://本机IP:8000/`
- 本机访问：`http://127.0.0.1:8000/`
- 首次登录强制修改初始密码
- 管理后台：`http://本机IP:8000/admin.html`
- 市场信息模块已下线；旧 `/market.html` 会跳回药品信息页，旧页面文件、市场数据与 `/market-api` 不再对外提供
- 代码更新后重启后端；前端 `index.html` 直接由 FastAPI 同源提供，不再用 `file://` 打开

首次部署前：

```powershell
copy .env.example .env
# 编辑 .env，至少填 MAIN_LLM_API_KEY；读扫描 PDF 再填 VISION_API_KEY
```

## 在 VS Code 启动

- `dev: backend` 启动主服务，监听 `0.0.0.0:8000`
- 旧 `dev: market` 为已下线的独立市场服务配置，当前主服务不再挂载市场 API
- 日志：VS Code 集成终端，或本机 `logs/server.err.log`（后台启动时重定向）
- 首次部署先执行 `scripts/manage_users.py create-admin`

## 环境变量

见 [`.env.example`](.env.example)。主要配置：

| 变量 | 用途 |
|---|---|
| `MAIN_LLM_API_KEY` / `MAIN_LLM_BASE_URL` / `MAIN_LLM_MODEL` | 主文本模型 |
| `MARKET_LLM_*` | 旧市场信息抽取模型（已下线，保留配置兼容） |
| `SEARCH_API_KEY` / `SEARCH_BASE_URL` | 搜索服务 |
| `VISION_API_KEY` / `VISION_BASE_URL` / `VISION_MODEL` | 视觉模型（DashScope / Qwen-VL） |
| `DATABASE_URL` | 默认项目目录下 `drug_agent.db` |
| `QUERY_CONCURRENCY` | 单次查询内并发数 |
| `QUERY_GLOBAL_CONCURRENCY` | 全局查询并发数，默认 1 |
| `YPCX_HOST` | 监听地址，默认 `0.0.0.0` |
| `YPCX_SESSION_DAYS` | 登录会话有效期，默认 7 天 |
| `YPCX_AUDIT_RETENTION_DAYS` | 审计日志保留天数，默认 180 天 |
| `YPCX_LOGIN_MAX_FAILURES` / `YPCX_LOGIN_WINDOW_SECONDS` | 登录失败限流阈值 |
| `REDIS_*` | 可选；无 Redis 时自动走内存缓存 |

`.env`、`.dxy_cookies.json`、`.edge-profile/`、`*.db*`、`venv/`、`logs/`、`snapshots/` 都不应提交。

## API 速查

认证：

- `POST /auth/login`
- `GET /auth/me`
- `POST /auth/logout`
- `POST /auth/change-password`

查询与药品：

- `GET /query/stream?drug_names=药A,药B`：SSE 查询流
- `GET /drugs`：已入库药品行
- `POST /drugs`：单行入库 / 更新
- `POST /drugs/approve-rows`：前端当前行整批入库
- `GET /manual/{acceptid}`：说明书下载
- `GET /stats/cost` / `GET /stats/usage`：管理员成本/调用明细

管理员：

- `GET /admin/users`
- `POST /admin/users`
- `PATCH /admin/users/{user_id}`
- `POST /admin/users/{user_id}/reset-password`
- `POST /admin/users/{user_id}/logout`
- `GET /admin/stats?days=7`
- `GET /admin/audit?date=&username=&action=&limit=`

页面：

- `/`（药品信息）、`/disease.html`（疾病信息）、`/login`、`/admin.html`、`/change-password.html`

疾病与图谱：

- `POST /diseases/search`：在线疾病检索（不自动入库，也计入查询统计）
- `GET /diseases` / `GET /diseases/{id}`：疾病库列表与详情
- `POST /diseases/atlas/generate`：按分型体系生成疾病图谱
- `POST /diseases/{id}/atlas`：保存自动版 / 人工修改版图谱记录

## 测试与检查

```powershell
.\venv\Scripts\ruff.exe check .
.\venv\Scripts\python.exe -m pytest -q
```

当前测试：`ruff` 全过；全量测试仅剩 1 个交接已知基线失败，其余通过。

CI 配置在 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)，push 和 PR 都会运行 ruff + pytest。

## 项目结构

```text
main.py                 FastAPI 路由、SSE、查询、入库、页面托管
auth.py                 密码哈希、会话、权限依赖、审计写入
auth_routes.py          登录/账号管理/管理员日志接口
agent.py                药品抽取与增量更新主流程
nmpa_source.py          NMPA 境外/境内查询
cde_source.py           CDE 说明书 + Playwright Chromium / Edge CDP 浏览器驱动
browser_search.py       真浏览器搜 Bing（说明书发现）
catalog_source.py       中国上市药品目录集
dxy_source.py           丁香园用药助手
yixue_source.py         医学百科（www.yixue.com）
baike_source.py         百度百科
ypk39_source.py         39 药品通
radical_equiv.py        Unicode 部首等价表（生成物）
models.py / db.py       SQLAlchemy 模型与 Session
build_dict.py           由年度医保目录 xlsx 生成 nhi_dictionary.json
indication_regex.py     说明书/医保材料适应症解析
indication_llm.py       简称/分型 think 模型归一
index.html              药品信息主页面
admin.html              管理后台（日志与账号）
login.html              登录页
change-password.html    修改密码页
disease.html            疾病信息与疾病图谱弹窗
disease_search.py       疾病在线检索与结构化抽取
disease_atlas.py        疾病图谱两阶段生成
market.html             旧市场信息页（已下线，仅备份）
market_module/          旧市场数据模块（已下线，仅备份）
scripts/manage_users.py 命令行建号/重置密码
docs/images/            流程图与架构图
tests/                  离线测试
```

## 已知限制

- **运行环境**：浏览器自动化依赖 Windows + Chromium/Edge + 桌面会话；纯 Linux 服务器需要重新适配
- **浏览器代理**：NMPA/CDE/用药助手共享浏览器；`Playwright Chromium` 用 `.browser-profile`，Edge 备用时用 `.edge-profile`，需要在本机维护登录态
- **SQLite**：单进程单机使用；多进程写入需要额外并发控制
- **局域网安全**：当前默认 HTTP；正式多机使用建议加 Caddy/Nginx HTTPS 反向代理和防火墙限制
- **前端依赖**：页面仍从 `unpkg.com` 引入 Vue / Element Plus / Tabulator / XLSX，弱网或外网受限时首屏会变慢；后续应本地化这些静态资源
- **外部站点**：NMPA、CDE、用药助手有反爬/登录态，失败时自动降级留空，不阻塞主流程
- **账号体系**：目前是本地用户名/密码，没有接入企业微信/LDAP/SSO

## Roadmap

- [x] 多用户登录、角色权限、操作审计、管理员日志页
- [x] 无草稿模式：结果只在前端，点入库写 APPROVED
- [x] 已在库药品增量查询
- [x] 全局查询队列、Edge 常驻复用
- [ ] 前端依赖本地化（移除 unpkg CDN 依赖）
- [ ] HTTPS 反向代理一键部署与账号 SSO
- [ ] 更细的逐字段证据链/冲突表
- [ ] 自动备份与告警推送（API 欠费、队列积压、浏览器异常）

## 相关文档

- [`AGENTS.md`](AGENTS.md)：项目内的开发约定与目录说明
- [`docs/nhi_normalization_spec.md`](docs/nhi_normalization_spec.md)：医保目录名称归一规则

## 成本与用量

每次 LLM / 搜索调用都会写一条记录，用于核算单药成本、定位高消耗阶段。

- 表：`llm_usage`、`search_usage`
- 接口：
  - `GET /stats/cost?days=7`
  - `GET /stats/usage?limit=50`
- 价目表：`config.LLM_PRICES`、`config.SEARCH_PRICES`
- 开关：`USAGE_LOG_ENABLED=0`、`SNAPSHOT_ENABLED=0`
- 快照：`snapshots/`（搜索命中、LLM 输入输出、PDF/PPT 字节），已加入 `.gitignore`
