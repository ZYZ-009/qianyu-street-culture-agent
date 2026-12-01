# qianyu-street-culture-agent

**把街区业态治理从"凭经验招商"变成"按空间证据调控"。**

一个面向文旅街区业态承载评估的垂直 Agent：以**六步不可跳过的状态机**为骨架，以**自建技能规范**约束分析流程，以**高德 MCP（千舆空间智能平台底层能力）**提供空间计算，所有结论都能回溯到一次具体的工具调用与原始返回。

参赛项目：**2026 高德千舆空间智能开发者大赛** · 参赛形式 **B（调用千舆 MCP 能力的独立垂直 Agent）**
示范街区：贵阳市云岩区文昌阁街道电台街 · 示范业态：精品咖啡

---

## 1. 要解决的问题

文旅街区有一条反复出现的衰退路径：某一业态被流量验证成功后，同类门店在极短时间内向同一街段聚集，形成同质化竞争；竞争转为价格战，单价与品质同时下滑；服务居民的日常业态被挤出，本地客群流失；热度周期结束后门店批量退出，只剩空铺与一次性游客动线。

这条路径的根源，是**短期流量变现**与**街区长期可持续运营**之间的冲突。具体表现为三对张力：

| 维度 | 短期一侧 | 长期一侧 |
| --- | --- | --- |
| 业态结构 | 什么火开什么，快速复制 | 互补错位，结构均衡 |
| 客群结构 | 依赖一次性打卡客 | 本地复购 + 适度游客 |
| 空间结构 | 向同一街段无限加密 | 分区分级，容量受控 |

街区管理者并不缺治理意愿，缺的是把"感觉"变成"证据"的手段。判断一条巷子是否已经商业化过载，需要同时回答几个问题：这段街巷步行可达范围内有多少同类门店、它们服务本地客还是游客、周边还保留多少服务居民日常的业态。这些答案分散在空间数据里，靠现场观感难以稳定复现，更难在部门之间形成统一口径。

落到执行层面，就是三个"说不清"：

1. **说不清饱和。** 同类门店达到什么密度才算过载，缺少统一的量化口径，招商讨论时各方只能各凭印象。
2. **说不清边界。** 分析范围常年用固定半径的圆，而老城街巷的路网密度、单行限制与院落出入口，会让直线距离与真实步行距离相差甚远。
3. **说不清时间。** 周末与节假日游客密集、工作日本地客流稀疏，不区分时段，承载力判断必然失真。

本项目不主张否定商业化。需要治理的是**节奏与结构**：哪些区段可以承载新增商业、哪些区段应当保护本地日常业态、某一业态在步行可达范围内是否已经过载。这三个问题恰好都是空间问题，也恰好可以用空间数据回答。

---

## 2. 功能特性

| # | 特性 | 说明 |
| --- | --- | --- |
| 1 | **六步状态机** | 定位锚定 → 业态采集 → 数据清洗 → 空间分段 → 指标计算 → 报告生成，顺序不可颠倒。当前状态决定"允许调哪些工具"，完成度由**代码判定**，不由模型自述 |
| 2 | **MCP 唯一网关** | 模型不直连高德 MCP，所有调用经由 `mcp_gateway/mcp_client.py`：参数校验 → 状态白名单 → 限流 → 超时重试 → 落库；接口层轮询状态并通过 SSE 推送 |
| 3 | **代码接管空间计算** | 去重、沿街排序、街段切分、密度、相邻间距、三色标签全部由 `spatial/spatial_calc.py` 计算，模型只接收结果，不参与算术 |
| 4 | **逐点坐标补全** | 周边检索与文本检索**不返回坐标**，清洗阶段对每个 POI 调 `maps_search_detail` 补齐经纬度、业态类型与地址，再按社区/道路/半径校验 `is_valid` |
| 5 | **证据链** | 每条结论可展开到：指标值 → 参与的 POI 集合 → 产生这批 POI 的 `MCP_CALL_RECORD` → 原始返回 JSON |
| 6 | **阈值热重算** | 改阈值只重算指标，不重跑 MCP 调用，秒级返回；答辩现场可实时演示"30% → 20% 结论怎么变" |
| 7 | **三色分段** | 街段按「限制段 / 可控段 / 引导段」上色，前端地图与报告分区使用同一份 `seg_tag` |
| 8 | **可导出** | 报告 Markdown、点位 CSV、证据包 JSON 三种导出，由后端生成字节流、前端 Blob 下载 |
| 9 | **降级可声明** | MCP 失败、样本不足、轮次用尽时按规范降级输出，并在报告"数据说明"中显式标注缺失项，绝不编造 |
| 10 | **真实底图零配置** | 后端用 Web 服务 Key 代理高德静态地图，前端默认自动显示真实高德底图；无需把 Key 填进浏览器，也无需 JSAPI 权限 |
| 11 | **表单 / 对话双模式** | 既可以逐项填表，也可以用一句自然语言描述任务；对话模式先解析成参数、让用户确认，再启动六步流水线，绝不绕过状态机 |

---

## 3. 系统架构

```
[前端]  frontend/index.html
  高德地图（JSAPI 2.0 / 静态底图 / 示意底图三级降级）· 参数输入 · 六步日志面板 · 报告面板 · 阈值滑块
        │  REST + SSE（status · done）
        ▼
[接口]  FastAPI  backend/main.py
  api/session_api.py · api/step_api.py · api/report_api.py · api/map_api.py · /api/health · /api/config
        │  同一进程内调用
        ▼
[中枢]  状态机  backend/service/harness_service.py
  S1..S6 状态推进 · 工具白名单 · 完成度代码判定 · 降级与轮次上限
  ↳ 同层调用：[计算] backend/spatial/spatial_calc.py
     Shapely 空间计算：去重 / 投影排序 / 切段 / 密度 / 间距 / 三色标签
        │ 工具调用请求（唯一出口）
        ▼
[网关]  MCP 网关  backend/mcp_gateway/mcp_client.py
  参数校验 · 状态白名单 · 限流 · 20s 超时 + 1 次重试 · 落库
        │  HTTPS（Streamable HTTP）
        ▼
[能力]  高德 MCP 托管端点  https://mcp.amap.com/mcp?key=<AMAP_MCP_KEY>
  （千舆空间智能平台底层能力）
  maps_geo · maps_regeocode · maps_around_search · maps_text_search
  maps_search_detail · maps_distance · maps_direction_walking
        │  SQLAlchemy 2.x ORM
        ▼
[存储]  SQLite（8 张表）
  SESSION · SKILL · ANALYSIS_STEP · THRESHOLD_CONFIG
  ANALYSIS_REPORT · MCP_CALL_RECORD · POI · STREET_SEGMENT
```

设计要点：

- **状态机是中枢。** 它不是"提示词里写清楚顺序"，而是"当前状态放行一个工具子集 + 代码校验完成条件"的硬约束；接入 LLM 决策层时，同一份状态定义再以 system prompt 尾段的形式注入（见 `skill/skill.md` 第一节）。
- **网关是唯一出口。** 越权调用、超半径、空关键词在网关层被拦下，并返回**纠偏信息**而不是抛异常，让上层能回到正轨。
- **空间计算与模型解耦。** 模型可以换（DeepSeek / Qwen / 其他 OpenAI 兼容模型），MCP 可以换，地图可以换；流程与判定标准不变。
- **当前版本为确定性调度。** 六步由后端按状态直接派发工具、按规则渲染报告，不依赖 LLM 也能完整跑通、回归与离线演示；LLM 决策层是同一接口上的可选扩展。

---

## 4. 目录结构

```
qianyu-street-culture-agent/
├── README.md                      # 项目说明、架构、接口、状态机、验收口径
├── skill/
│   └── skill.md                   # 业务技能规范 v2.0：系统提示词 + 六步规则 + 输出模板
├── docs/
│   ├── proposal.md                # 参赛方案正文（可直接提交评审）
│   └── er-mermaid.md              # 8 表 ER 图（Mermaid）+ 字段明细 + 建表要点
├── frontend/
│   └── index.html                 # 单页前端：地图打点、街段上色、日志、报告、阈值滑块、导出
├── backend/
│   ├── main.py                    # FastAPI 入口：挂载 /api 路由 + /api/health + /api/config + 静态前端
│   ├── config.py                  # 环境变量与默认配置（MCP 地址、DB、阈值默认值、LLM 可选）
│   ├── db/
│   │   ├── models.py              # 8 张表的 SQLAlchemy ORM 模型与关系
│   │   └── database.py            # 引擎/会话工厂、建表、SQLite PRAGMA
│   ├── api/
│   │   ├── session_api.py         # 会话创建/查询/启动/多候选确认/阈值重算/SSE
│   │   ├── step_api.py            # 步骤、调用记录、POI 图层、街段图层、结构指标
│   │   ├── report_api.py          # 报告生成与读取、三种格式导出
│   │   └── map_api.py             # 高德静态底图代理（服务端 Key，前端无需填写）
│   ├── service/
│   │   ├── harness_service.py     # 六步状态机：白名单、完成度代码判定、降级推进
│   │   └── task_parser.py         # 对话模式：自然语言 → 城市/街区/业态/视角/半径
│   ├── mcp_gateway/
│   │   └── mcp_client.py          # MCP 唯一出口：校验/限流/超时重试/落库/事件推送
│   └── spatial/
│       └── spatial_calc.py        # Shapely 空间计算：去重、沿街排序、切段、密度、标签
├── .env.example                   # 环境变量模板（不含真实 Key）
└── requirements.txt               # fastapi / uvicorn / sqlalchemy / shapely / pydantic / httpx / python-dotenv
```

> 交付时仓库根目录名即 `qianyu-street-culture-agent/`；后端一律以 `backend.*` 为模块路径，因此**必须从仓库根目录启动**。

---

## 5. 快速开始

### 5.1 环境要求

- Python **3.10+**；可访问外网（`https://mcp.amap.com`）
- 高德开放平台 Web 服务 Key，且已在**千舆空间智能平台**开通 MCP 托管端点权限

### 5.2 安装与启动（PowerShell）

```powershell
# 1) 进入仓库根目录（本地目录名即交付仓库名 qianyu-street-culture-agent）
cd "E:\千舆 高德空间智能开发者大赛"
# 2) 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1
# 3) 安装依赖
python -m pip install --upgrade pip
pip install -r requirements.txt
# 4) 准备环境变量并填入 AMAP_MCP_KEY
Copy-Item .env.example .env
notepad .env
# 5) 启动服务（模块路径为 backend.*，必须在仓库根目录执行）
uvicorn backend.main:app --reload --port 8000
# 6) 打开前端
Start-Process "http://127.0.0.1:8000/"
```

> 若 PowerShell 禁止运行脚本，先执行：`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`。
> 若 `.venv` 激活失败，可直接用绝对路径解释器：`& ".\.venv\Scripts\python.exe" -m uvicorn backend.main:app --reload --port 8000`。

### 5.3 环境变量

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `AMAP_MCP_KEY` | ✅ | — | 高德 Web 服务 Key，用于 MCP 端点与 `/api/map/staticmap` 静态底图代理 |
| `AMAP_MCP_URL` | ❌ | `https://mcp.amap.com/mcp` | 端点基址，实际请求为 `${AMAP_MCP_URL}?key=${AMAP_MCP_KEY}` |
| `AMAP_MCP_TIMEOUT` | ❌ | `20` | 单次调用超时（秒）；`AMAP_MCP_MAX_RETRY` 控制重试次数（默认 1） |
| `DATABASE_URL` | ❌ | `sqlite:///./backend/data/qianyu.db` | 相对路径以仓库根为基准，目录不存在时自动创建 |
| `DEFAULT_RADIUS` 等 5 项 | ❌ | `300` / `20` / `1.5` / `0.30` / `0.15` | 阈值默认值，写入 `THRESHOLD_CONFIG`，前端与接口可覆盖 |
| `SEGMENT_LENGTH`、`GAP_BREAK` | ❌ | `100` / `120` | 切段长度与断段间距（米） |
| `MCP_MAX_DETAIL_PER_STEP` | ❌ | `45` | 单步详情补全上限；配套 `MCP_MAX_TOTAL_CALLS=150` 防配额失控 |
| `LLM_ENABLED` | ❌ | `false` | 预留：当前版本报告由确定性模板生成，无需 LLM 即可完整运行 |
| `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL` | ❌ | — / — / `qwen-plus` | 预留：接入 OpenAI 兼容决策层时使用 |

> 前端真实底图默认走**服务端静态地图代理**：后端用 `AMAP_MCP_KEY`（Web 服务 Key）请求高德静态地图，前端只访问同源 `/api/map/staticmap`，**无需在页面填写 Key** 就能看到真实高德底图与 POI/街段叠加。若想用可缩放、可拖拽的 JSAPI 地图，再在页面右上「地图设置」填 **JSAPI Key + 安全密钥**；填 **Web 服务 Key** 则改为浏览器直连静态底图。Key 仅保存在浏览器 `localStorage`，不写入 `.env`、不入库。

`.env.example` 只保留占位值（如 `AMAP_MCP_KEY=your_amap_web_service_key_here`），不落任何真实 Key；`.env` 不入版本库。

### 5.4 两种输入方式

- **表单填写**：逐项选择城市、街区、业态、视角、半径，适合明确参数。
- **对话描述**：点「对话描述」，输入一句话，例如：

  > 帮我评估一下贵阳市云岩区文昌阁街道电台街的精品咖啡，看看还能不能再开、该补什么业态；用治理视角，检索半径 300 米。

  后端先解析出城市/街区/业态/视角/半径，返回确认卡片；你点「确认并开始分析」后才会创建会话并启动六步。缺字段时会在对话里继续追问，不会猜。

  也可直接访问 `http://127.0.0.1:8000/?input=chat` 打开对话模式。

### 5.5 冒烟验证
```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/health"                              # 健康检查
$body = @{ city="贵阳市"; street="云岩区文昌阁街道电台街"; target_category="精品咖啡"; view="治理"; radius=300 } | ConvertTo-Json
$sid = (Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/session" -ContentType "application/json" -Body $body).session_id
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/session/$sid/start"     # 无 body，启动六步
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/session/$sid/steps"                  # 六步进度
```

预期：`/steps` 返回 6 条记录，`step_state` 依次由 `待执行` 变为 `执行中`，最终为 `成功`（降级时为 `部分完成`，异常时为 `失败`，并在报告中列出缺失项）。

---

## 6. API

统一前缀 `/api`，请求与响应均为 JSON（SSE 除外）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/session` | 创建会话：body `{city, street, target_category, view, radius, task_name}`，返回会话（含 6 条步骤） |
| `POST` | `/api/session/parse-task` | 对话模式：body `{text}`，把一句自然语言解析为 `{city, street, target_category, view, radius}` 与缺失项 |
| `GET` | `/api/session` | 最近会话列表（`?limit=20`） |
| `GET` | `/api/session/{id}` | 会话详情（含六步状态与 `target_scope`） |
| `POST` | `/api/session/{id}/start` | 启动六步流水线（无 body；已在运行返回 409） |
| `POST` | `/api/session/{id}/confirm` | 地理编码多候选时确认锚点：body `{index}` |
| `GET` | `/api/session/{id}/stream` | SSE：推送 `status`（含六步进度）与 `done`，其间每 15s 心跳 `: ping` |
| `GET` | `/api/session/{id}/steps` | 六步状态列表；`/steps/{step_no}` 取单步详情 |
| `GET` | `/api/session/{id}/calls` | MCP 调用记录（证据链原料，含入参与原始返回） |
| `GET` | `/api/session/{id}/pois` | POI 图层（GeoJSON FeatureCollection，含 `is_valid`、`seg_id`） |
| `GET` | `/api/session/{id}/segments` | 街段图层（含起终点坐标与 `seg_tag`，供地图画线上色） |
| `GET` | `/api/session/{id}/metrics` | 结构指标 + 生效阈值 + 告警项 |
| `POST` | `/api/session/{id}/threshold` | 修改阈值并**只重算指标**（不重跑 MCP），返回新指标与新分段标签 |
| `GET` | `/api/session/{id}/report` | 读取报告正文（Markdown） |
| `POST` | `/api/session/{id}/report` | 按现有数据（重新）生成报告并落库 |
| `GET` | `/api/session/{id}/export?fmt=md\|csv\|json` | 导出：报告 Markdown / 点位 CSV / 证据包 JSON |
| `GET` | `/api/health` | 健康检查：DB 连通、MCP 是否已配置、当前加载的 skill |
| `GET` | `/api/config` | 前端配置：默认阈值、调用限额、可选视角与业态、六步定义、静态底图代理可用性 |
| `GET` | `/api/map/staticmap` | 高德静态底图代理：`location=lng,lat&zoom=16&size=750*500&scale=2`，返回 PNG；Key 只在服务端 |

约定：所有错误返回 `{"detail": "..."}`，HTTP 状态码区分 4xx（入参/状态越权）与 5xx（内部错误）。`POST /threshold` 的语义是**重算**而非**重跑**——它读取已落库的 POI 与街段重新计算密度倍数判定、结构占比与 `seg_tag`，因此响应在秒级。导出走"后端生成字节流 → 前端 Blob 下载"，绕开浏览器沙盒限制，不做本地落盘依赖。

---

## 7. 数据模型（8 张表）

完整 ER 图与逐字段说明见 [`docs/er-mermaid.md`](docs/er-mermaid.md)。

| # | 表 | 主键 | 关键字段 | 作用 |
| --- | --- | --- | --- | --- |
| 1 | `SESSION` | `session_id` | `task_name`、`status`、`target_scope`、`skill_id` | 一次分析一个会话，隔离数据与上下文 |
| 2 | `SKILL` | `skill_id` | `skill_name`、`skill_content`、`update_time` | 技能规范全文与版本，保证事后可追溯"用的是哪一版规则" |
| 3 | `ANALYSIS_STEP` | `step_id` | `step_no`、`step_name`、`step_start`、`step_end`、`step_state` | 一 session 六条，记录每步起止与状态 |
| 4 | `THRESHOLD_CONFIG` | `cfg_id` | `radius_default`、`cluster_dist`、`density_multiple`、`bus_ratio`、`daily_ratio` | 一 session 一条，存**实际生效**参数而非默认值 |
| 5 | `ANALYSIS_REPORT` | `report_id` | `report_content`、`evidence_ref`、`generate_time` | 报告正文 + 证据索引 JSON |
| 6 | `MCP_CALL_RECORD` | `call_id` | `tool_name`、`input_params`、`raw_result`、`call_time`、`cost_count` | 证据链核心：每次调用的入参与原始返回 |
| 7 | `POI` | `poi_id`（物理主键 `session_id + poi_id`） | `name`、`type`、`lng`、`lat`、`road`、`is_valid`、`poi_detail`、`seg_id` | 清洗后的点位，`is_valid` 承载判定，不物理删除 |
| 8 | `STREET_SEGMENT` | `seg_id` | `start_lng/lat`、`end_lng/lat`、`length`、`seg_tag`、`density`、`avg_gap` | 街段几何 + 密度指标 + 三色标签 |

关系：`SKILL 1:N SESSION`；`SESSION 1:N ANALYSIS_STEP`、`1:1 THRESHOLD_CONFIG`、`1:N ANALYSIS_REPORT / POI / STREET_SEGMENT`；`ANALYSIS_STEP 1:N MCP_CALL_RECORD`；`STREET_SEGMENT 1:N POI`。

两个刻意的设计取舍：

1. **POI 不物理删除。** 被剔除的点位把 `is_valid` 置 `false`，留在表里。因为报告里要写"清洗前 N 条、剔除 M 条、有效 N−M 条"，删了就说不清。
2. **街段存端点坐标。** 只存"第 3 段、长度 100 米"前端画不出线。必须能按 `seg_tag` 在地图上画线并上色。

---

## 8. 六步状态机

状态机在 `backend/service/harness_service.py`。每一步的 `完成条件` 由代码计算，模型不能声明完成。

| 状态 | 步骤 | 允许调用的工具 | 完成条件（代码判定） |
| --- | --- | --- | --- |
| **S1** | 定位锚定 | `maps_geo`、`maps_regeocode` | 中心点 `lng/lat` 已解析**且**归属校验完成（`maps_regeocode` 返回的区县/街道与输入街区一致，或差异已写入 `target_scope`） |
| **S2** | 业态采集 | `maps_around_search`、`maps_text_search` | 目标业态 POI ≥ 1 **且** 互补业态类别 ≥ 2 |
| **S3** | 数据清洗 | `maps_search_detail`、`maps_regeocode` | 每条 POI 的 `lng/lat` 非空 **且** `is_valid` 已判定（无 NULL） |
| **S4** | 空间分段 | `maps_distance`、`maps_direction_walking` | 沿街排序完成、街段已生成、每段 `density` 与 `avg_gap` 非空 |
| **S5** | 指标计算 | 无（只做本地计算） | 结构指标（目标业态占比、日常业态占比、紧密相邻对数）已生成，`seg_tag` 已赋值 |
| **S6** | 报告生成 | 无 | `ANALYSIS_REPORT` 已落库，`evidence_ref` 非空，正文含十个规定章节 |

三重约束：

1. **工具白名单。** 不在当前状态允许列表里的工具，网关直接拒绝，并返回纠偏提示："当前处于第二步业态采集，不允许调用 `maps_distance`，请先完成点位采集。"
2. **状态指令注入（LLM 扩展点）。** 接入模型时，每轮调用前把"当前第几步 / 本步目标 / 本步允许工具 / 已完成 / 待完成"追加进 system prompt 末尾；当前确定性版本由状态机直接派发，不经过模型。
3. **完成度代码校验。** 未满足 → 不推进，返回"还缺 X"；满足 → 推进状态（接入模型时同时注入新状态指令）。

关键事实：**`maps_search_detail` 是唯一返回经纬度 `location` 的工具。** 周边检索与文本检索只返回 `id / name / address / typecode`，因此 S3 必须逐点调用 `maps_search_detail` 补全坐标、业态类型与地址，再用社区/道路/半径校验 `is_valid`。

---

## 9. 指标与阈值

阈值全部可配置，默认值写在 `THRESHOLD_CONFIG`，可被 `POST /threshold` 覆盖。

| 指标 | 计算口径 | 默认值 | 配置字段 | 判断方向 |
| --- | --- | --- | --- | --- |
| 普查半径 | 采样点周边检索半径（米） | `300` | `radius_default` | 街区尺度小时降 200，大时升 500；**上限 1000** |
| 紧密相邻阈值 | 视为"扎堆"的两店间距（米） | `20` | `cluster_dist` | 该间距内成对门店数越多，扎堆风险越高 |
| 高密判定倍数 | 段密度 / 街区均值 | `1.5` | `density_multiple` | 超过即标记为高密段 |
| 目标业态占比 | 目标业态 / 全部已检索业态 | `0.30` | `bus_ratio` | 过高 → 结构单一化 |
| 日常业态占比 | 居民日常业态 / 全部 | `0.15` | `daily_ratio` | 过低 → 生活功能流失 |

分时客流比的初值取 `1.5`（周末/工作日），但当前**未接入真实分时客流能力**，见第 12 节。

报告必须写明本次阈值的来源；未标定时统一标注：**阈值未经本地标定，结论仅供参考。**

---

## 10. 证据链

一条结论的完整链路（下列数值为格式示意，非实跑结果）：

```
结论（S4-3 段为限制段）
  └─ 指标（density=6.7 家/100m，avg_gap=12.4m，bus_ratio=0.41）
       └─ POI 集合（poi_id 列表，均 is_valid=true）
            └─ MCP_CALL_RECORD（call_id → tool_name / input_params / raw_result）
```

`ANALYSIS_REPORT.evidence_ref` 存 JSON 索引，实际结构如下（取自真实导出）：

```json
{
  "session_id": "…",
  "task_name": "云岩区文昌阁街道电台街 · 精品咖啡业态分析",
  "generated_at": "2026-12-01 09:20:12",
  "skill_id": "skill-f806cc3bb7e6c75b",
  "scope": { "city": "贵阳市", "street": "…", "target_category": "精品咖啡", "radius": 300, "anchor_lng": 106.7147, "anchor_lat": 26.5814 },
  "thresholds": { "radius_default": 300, "cluster_dist": 20, "density_multiple": 1.5, "bus_ratio": 0.3, "daily_ratio": 0.15 },
  "metrics": { "sample_size": 40, "target_count": 18, "target_ratio": 0.45, "segment_tags": { "限制段": 1, "可控段": 5, "引导段": 3 } },
  "call_ids": ["…"],
  "poi_ids": ["B0IAT7T9JR"],
  "valid_poi_ids": ["…"],
  "seg_ids": ["f8eef85a-SEG-01"],
  "calls_by_tool": { "maps_search_detail": { "count": 45, "failed": 0, "avg_cost_ms": 120 } }
}
```

前端「证据链」面板把该 JSON 渲染成可展开的树；`GET /api/session/{id}/calls` 与 `/pois` 提供逐条明细，报告第九节给出「结论 → 指标 → 数据来源 → 工具 → 参数」的对照表。导出证据包时，`MCP_CALL_RECORD` 全量（含 `raw_result`）+ `POI` 全量 + 街段 + 指标 + 报告打包为一个 JSON，保证评审可以离线复核。

---

## 11. 验证与降级策略

### 11.1 交付前自查

- [ ] 换一条没跑过的街区，不改代码能跑通
- [ ] 人为诱导模型跳步（在 S2 就要求算密度），能被白名单拦下
- [ ] 报告里每个数字都能在 `/calls` 与 `/pois` 里点开看到来源
- [ ] 改阈值能秒级重算，不重跑 MCP
- [ ] 地图上街段按「限制段 / 可控段 / 引导段」三色区分
- [ ] `md / csv / json` 三种导出都能正常下载
- [ ] 断网或 MCP 超时不崩溃，有降级输出
- [ ] 抽查 5 条结论逐条溯源，无编造

### 11.2 降级矩阵

| 故障 | 系统行为 | 报告表现 |
| --- | --- | --- |
| 单个 MCP 调用超时（默认 20s） | 重试 1 次；仍失败则记为该点位"数据缺失"，不中断流程 | 「数据说明」列出缺失项 |
| 某个检索调用失败 | 捕获后记录告警，继续其它采样点/互补业态检索，不整体崩溃 | 「数据说明」注明失败工具与缺失类别 |
| 单步完成条件未满足 | 该步骤标记 `部分完成`，按已有数据继续后续步骤（硬异常才 `失败`） | 「数据说明」写明缺失项，结论降级 |
| 调用量达上限（`MCP_MAX_TOTAL_CALLS=150`） | 停止新增调用，基于已有数据出报告 | 「数据说明」标注未完成项 |
| 清洗后样本 < 10 | 标记「样本不足」 | 只给趋势提示，不给分区分级建议 |
| 目标业态点位为 0 | 先换同义词重试一次，仍为 0 则终止分析 | 如实输出"该街区无此业态"，不给建议 |
| 地理编码多候选且跨区县 | 暂停（`pending_confirm`），返回候选列表等 `/confirm` | 不自行选择 |
| `LLM_ENABLED=false`（默认） | 状态机走确定性派发路径 | 报告由确定性模板生成，结论仍来自代码计算 |

核心原则：**宁可降级输出并声明，不要卡死，也不要编数据。**

---

## 12. 能力边界

写清楚"现在做不到什么"，比写"什么都能做"更可信。

| 能力 | 当前状态 | 说明 |
| --- | --- | --- |
| 地理编码 / 逆地理编码 | ✅ 已接入 | `maps_geo` / `maps_regeocode` |
| POI 检索与逐点详情补全 | ✅ 已接入 | `maps_around_search` / `maps_text_search` / `maps_search_detail` |
| 距离测量与步行路径 | ✅ 已接入 | `maps_distance`（`type=0/1/3`）、`maps_direction_walking` |
| 步行等时圈 | ⚠️ 近似 | 高德 MCP 未提供等时圈算子。当前用"中心点 + 多点步行路径采样 + 固定半径路网修正"逼近，报告标注为**近似可达范围**，不宣称真实等时圈 |
| 分时客流热力 | ❌ 未接入 | 千舆时序热力能力仍在申请/对接中。当前改用**替代信号**（业态类型组合、居住载体与文旅吸引物分布、点位营业时间字段）做间接推断，报告统一标注「间接推断，非实测客流」 |
| 经营年限 / 供应链 / 租金 / 产权 | ❌ 未接入 | 无法从空间数据获得，只输出「线索待核」，交管理部门实地确认；明确不替代实地踏勘与行政审批 |

因此，本项目的所有"时段""客群"结论都是**结构性推断**，不是客流实测。这一点在方案正文与报告模板中均被强制标注。

---

## 13. 数据合规

- 分析单元为**街段、业态类别与检索范围**，不对个体进行画像或行为追踪。
- 不采集、不推断个人身份信息；仅使用平台返回的公开 POI 数据与聚合统计结果。
- 报告只描述空间结构，**不评价具体商户经营好坏**，不输出投资建议。
- 保护线索输出的是「待核线索」而非结论，须由管理部门依职权核实后方可使用。
- 演示中的点位仅用于空间分析示意，**不代表当前空置、可租或可经营**。
- 仓库不含任何真实 API Key；`.env` 不入版本库，`.env.example` 只留空值。

---

## 14. 路线图

| 阶段 | 目标 | 状态 |
| --- | --- | --- |
| 近期 | 六步状态机 + 空间计算 + 证据链 + 三色分段在电台街跑通；阈值配置面板与热重算；报告十节模板定稿 | 已完成（本次交付） |
| 中期 | 阈值在贵阳样本上做首次标定，把"未经标定"标注降到局部 | 计划 |
| 中期 | 等时圈从"近似"升级为真实路网多点采样（`maps_direction_walking` 批量配对 + 边界断点检查） | 计划 |
| 中期 | 接入千舆时序热力能力，替换当前替代信号，报告取消「间接推断」标注 | 申请中 |
| 远期 | 季度复算（输出结构变化曲线而非单次快照）；多街区 / 多业态批量评估与规范参数化迁移 | 设想 |

---

## 15. License 与致谢

本项目采用 **MIT License** 发布，允许商用与二次开发，保留版权声明即可。

致谢：**高德开放平台 / 千舆空间智能平台**提供 MCP 托管端点与空间数据能力（本项目工具层的全部来源）；**2026 高德千舆空间智能开发者大赛**提供赛题方向与形式 B 参赛框架；以及 FastAPI、SQLAlchemy、Pydantic、Shapely、httpx 等开源项目。

> 街区治理不缺热情，缺的是可复核的依据。空间智能的价值，正在于把依据做成可以被别人反复检查的东西。
