# 数据模型：8 表 ER 图与字段说明

本文是 `qianyu-street-culture-agent` 的数据模型基准文档，对应 `HARNESS/harness流程图.png`（数据实体关系图）与 `backend/db/models.py`（SQLAlchemy ORM）。

三处必须保持一致：**本文的 Mermaid ER 图、本文的字段明细表、代码中的 ORM 模型**。任何一处改动都要同步另外两处。

设计前提：

- 存储用 SQLite，开发与演示同构，零部署。
- 8 张表覆盖"会话 → 步骤 → 调用 → 点位 → 街段 → 指标 → 报告"的完整链路，不引入额外业务表。
- 主键统一用 `string`（`uuid4` 十六进制），不用自增整数：便于跨环境合并、便于外部引用、不会因重建库导致 `call_id` 语义漂移。
- 清洗只打标记不删数据，因此 `POI` 表同时承载"有效点位"与"被剔除点位"。

---

## 一、ER 图

```mermaid
erDiagram
    SKILL ||--o{ SESSION : "加载于"
    SESSION ||--o{ ANALYSIS_STEP : "包含 6 个分析步骤"
    SESSION ||--|| THRESHOLD_CONFIG : "绑定一套阈值参数"
    SESSION ||--o{ ANALYSIS_REPORT : "产出分析报告"
    SESSION ||--o{ POI : "采集多个 POI 点位"
    SESSION ||--o{ STREET_SEGMENT : "划分多条街段"
    ANALYSIS_STEP ||--o{ MCP_CALL_RECORD : "发起多条 MCP 调用"
    STREET_SEGMENT ||--o{ POI : "包含多个 POI 点位"

    SESSION {
        string session_id PK "会话唯一 ID"
        datetime create_time "会话创建时间"
        string task_name "任务名称，如 贵阳电台街咖啡分析"
        string status "会话状态：ready/running/completed/partial/failed/pending_confirm"
        string target_scope "分析范围与运行期派生信息（JSON 文本）"
        string skill_id FK "所用技能规范 ID（可空）"
    }

    SKILL {
        string skill_id PK "技能规范 ID"
        string skill_name "项目名称，如 持久性文旅街区建设"
        text skill_content "完整 skill.md 文本"
        datetime update_time "更新时间"
    }

    ANALYSIS_STEP {
        string step_id PK "步骤 ID"
        string session_id FK "所属会话"
        int step_no "步骤序号 1-6"
        string step_name "步骤名称：定位锚定/业态采集/数据清洗/空间分段/指标计算/报告生成"
        datetime step_start "步骤开始时间"
        datetime step_end "步骤结束时间"
        string step_state "状态：待执行/执行中/成功/失败/部分完成"
    }

    THRESHOLD_CONFIG {
        string cfg_id PK "配置 ID"
        string session_id FK "绑定会话"
        float radius_default "默认检索半径（米）"
        float cluster_dist "扎堆判定距离阈值（米）"
        float density_multiple "过载倍数阈值"
        float bus_ratio "目标业态占比阈值"
        float daily_ratio "便民业态最低占比阈值"
    }

    ANALYSIS_REPORT {
        string report_id PK "报告 ID"
        string session_id FK "所属会话"
        text report_content "完整分析报告正文"
        json evidence_ref "证据索引：关联 POI、MCP 调用记录"
        datetime generate_time "报告生成时间"
    }

    MCP_CALL_RECORD {
        string call_id PK "调用记录 ID"
        string step_id FK "归属分析步骤"
        string tool_name "MCP 工具名：maps_geo/maps_regeocode/maps_around_search/maps_text_search/maps_search_detail/maps_distance/maps_direction_walking"
        json input_params "调用入参"
        json raw_result "MCP 原始返回数据"
        datetime call_time "调用时间"
        int cost_count "单次调用耗时（毫秒；字段名沿用 ER 图）"
    }

    POI {
        string poi_id PK "POI 唯一标识（高德 POI id）"
        string session_id FK "归属本次分析会话"
        string name "店铺名称"
        string type "业态大类：咖啡/文创/住宿/餐饮/零售/日常服务"
        float lng "经度"
        float lat "纬度"
        string road "所属道路"
        boolean is_valid "综合清洗后是否采用：true 保留 / false 剔除 / NULL 未判定"
        string poi_detail "POI 详情信息（maps_search_detail 返回的 JSON 文本）"
        string seg_id FK "所属街段 ID（可空）"
    }

    STREET_SEGMENT {
        string seg_id PK "街段 ID"
        string session_id FK "所属会话"
        float start_lng "起点经度"
        float start_lat "起点纬度"
        float end_lng "终点经度"
        float end_lat "终点纬度"
        float length "街段长度（米）"
        string seg_tag "标签：待评估/限制段/可控段/引导段"
        float density "业态密度（家/100m）"
        float avg_gap "店铺平均间距（米）"
    }
```

上图 8 个实体、8 条关系。渲染时建议使用支持 Mermaid 的 Markdown 预览器（GitHub、VS Code、Typora 均可）。

---

## 二、字段明细

### 2.1　SESSION（分析会话）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `session_id` | string | PK | `uuid4().hex`，前端首个请求创建并回传 |
| `create_time` | datetime | NOT NULL | 会话创建时间（ISO 8601 字符串存储） |
| `task_name` | string | NOT NULL | 任务名称，用于列表展示，如"贵阳电台街咖啡分析" |
| `status` | string | NOT NULL | `ready` / `running` / `completed` / `partial` / `failed` / `pending_confirm` |
| `target_scope` | string | NOT NULL | JSON 文本：城市/街区/业态/视角/半径，以及运行期写入的中心点、归属结论、指标与告警 |
| `skill_id` | string | FK → `SKILL.skill_id`，可空 | 本次分析使用的技能规范版本，用于事后追溯 |

一个 session 隔离一套数据：步骤、点位、街段、阈值、报告、调用记录全部按 `session_id` 分区。不做用户体系，大赛无需登录。

### 2.2　SKILL（技能规范）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `skill_id` | string | PK | 规范 ID，建议含版本，如 `qianyu-skill-v2.0` |
| `skill_name` | string | NOT NULL | 项目名称，如"持久性文旅街区建设" |
| `skill_content` | text | NOT NULL | `skill.md` 全文，配合内容哈希可判定"是否换过版本" |
| `update_time` | datetime | NOT NULL | 规范更新时间 |

规范热重载时写一条新记录（或更新 `update_time` 与内容），`SESSION.skill_id` 指向加载时的版本。**业务规则不硬编码进代码**，改规则等于改这张表里的文本。

### 2.3　ANALYSIS_STEP（分析步骤）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `step_id` | string | PK | 步骤 ID |
| `session_id` | string | FK → `SESSION.session_id`，NOT NULL | 所属会话 |
| `step_no` | int | NOT NULL，1—6 | 步骤序号，与六步一一对应 |
| `step_name` | string | NOT NULL | `定位锚定` / `业态采集` / `数据清洗` / `空间分段` / `指标计算` / `报告生成` |
| `step_start` | datetime | 可空 | 进入该状态时写入 |
| `step_end` | datetime | 可空 | 该状态完成或降级退出时写入 |
| `step_state` | string | NOT NULL | `待执行` / `执行中` / `成功` / `失败` / `部分完成` |

一个 session 固定 6 条，创建会话时批量初始化。唯一约束 `(session_id, step_no)` 防止重复插入。`部分完成` 表示"降级推进"（该步有缺失但流程继续），`失败` 表示该步异常终止；两者都会在报告的「数据说明」里对应一条缺失说明。下一步的执行以"上一步为 `成功` 或 `部分完成`"为前置条件，因此跳步在代码层就被挡住。

### 2.4　THRESHOLD_CONFIG（阈值配置）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `cfg_id` | string | PK | 配置 ID |
| `session_id` | string | FK → `SESSION.session_id`，**UNIQUE**，NOT NULL | 一会话一条，实现 1:1 |
| `radius_default` | float | NOT NULL，默认 `300` | 默认检索半径（米），硬上限 1000 |
| `cluster_dist` | float | NOT NULL，默认 `20` | 扎堆判定距离（米） |
| `density_multiple` | float | NOT NULL，默认 `1.5` | 高密判定：段密度 / 街区均值 |
| `bus_ratio` | float | NOT NULL，默认 `0.30` | 目标业态占比阈值 |
| `daily_ratio` | float | NOT NULL，默认 `0.15` | 便民业态最低占比阈值 |

存**实际生效值**而非默认值：用户在前端拖动滑块后写回本表，报告据此计算并在"数据说明"中注明来源。`POST /threshold` 走本表 → 重算指标，不重跑 MCP。

### 2.5　ANALYSIS_REPORT（分析报告）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `report_id` | string | PK | 报告 ID |
| `session_id` | string | FK → `SESSION.session_id`，NOT NULL | 所属会话 |
| `report_content` | text | NOT NULL | 十节模板正文（Markdown） |
| `evidence_ref` | json | NOT NULL | 证据索引：`scope / thresholds / metrics / call_ids / poi_ids / seg_ids / calls_by_tool` |
| `generate_time` | datetime | NOT NULL | 生成时间 |

一个 session 对应一份报告：重新生成时覆盖同一 `report_id` 的正文与 `evidence_ref`。`evidence_ref` 是报告可复核的关键，导出证据包时与 `MCP_CALL_RECORD`、`POI` 一起打包。

### 2.6　MCP_CALL_RECORD（MCP 调用记录）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `call_id` | string | PK | 调用记录 ID |
| `step_id` | string | FK → `ANALYSIS_STEP.step_id`，NOT NULL | 归属哪一步，用于按步骤回放 |
| `tool_name` | string | NOT NULL | 真实工具名，7 个之一（见上表注释） |
| `input_params` | json | NOT NULL | 入参原文，如 `{"keywords":"咖啡","location":"106.71,26.58","radius":"300"}` |
| `raw_result` | json | NOT NULL | 原始返回，不做裁剪，供离线复核 |
| `call_time` | datetime | NOT NULL | 调用时间 |
| `cost_count` | int | NOT NULL，默认 `0` | 单次调用耗时（毫秒），供证据链与前端日志展示；调用次数由记录行数统计 |

这是证据链的原料表，也是审计入口：任何一条结论都可以顺着 `call_ids` 回到这里，看到当时的入参与返回。**不裁剪 `raw_result`** 是刻意选择——裁剪过的原始数据不再是原始数据。

### 2.7　POI（兴趣点）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `poi_id` | string | PK | 直接采用高德 POI `id`（如 `B0IAT7T9JR`），天然去重 |
| `session_id` | string | FK → `SESSION.session_id`，NOT NULL | 归属会话 |
| `name` | string | NOT NULL | 店铺名称 |
| `type` | string | 可空 | 业态大类（由 `maps_search_detail` 的 `type` 归一化得出） |
| `lng` | float | 可空 | 经度；检索阶段为空，清洗补全后写入 |
| `lat` | float | 可空 | 纬度；同 `lng` |
| `road` | string | 可空 | 所属道路，由 `maps_regeocode` 与地址解析得出 |
| `is_valid` | boolean | **三态**，可空 | `true` 保留 / `false` 剔除 / `NULL` 未判定。S3 完成条件是"无 NULL" |
| `poi_detail` | string | 可空 | `maps_search_detail` 返回的 JSON 文本（含 address、type、opentime2 等） |
| `seg_id` | string | FK → `STREET_SEGMENT.seg_id`，可空 | 所属街段；S4 切段后回填 |

三个关键点：

- **`is_valid` 是三态而不是二态。** `NULL` 表示"还没判定"，这让"清洗是否完成"成为可代码检查的条件。如果用默认 `false`，未判定与已剔除无法区分，S3 的完成条件就没法判定。
- **不物理删除。** 被剔除的点位保留在表中，报告才能写出"清洗前 N 条、剔除 M 条、有效 N−M 条"并逐条解释原因。
- **业务主键与物理主键。** ER 图以 `poi_id` 作为业务主键（高德 POI id 天然唯一）；ORM 落库时使用 `(session_id, poi_id)` 联合主键，使同一门店在不同会话中各留一份清洗结果、互不覆盖。两者语义一致，只是后者多带一层会话隔离。

### 2.8　STREET_SEGMENT（街段）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `seg_id` | string | PK | 街段 ID |
| `session_id` | string | FK → `SESSION.session_id`，NOT NULL | 所属会话 |
| `start_lng` | float | NOT NULL | 起点经度 |
| `start_lat` | float | NOT NULL | 起点纬度 |
| `end_lng` | float | NOT NULL | 终点经度 |
| `end_lat` | float | NOT NULL | 终点纬度 |
| `length` | float | NOT NULL | 街段长度（米），由端点间距离派生 |
| `seg_tag` | string | NOT NULL | `待评估`（切段初值）→ `限制段` / `可控段` / `引导段`（指标计算后赋值） |
| `density` | float | 可空 | 业态密度（家/100m） |
| `avg_gap` | float | 可空 | 段内门店平均间距（米） |

存端点坐标而不是只存长度，是为了让前端能画出这条线并按 `seg_tag` 上色。只给"第 3 段、长度 100 米"，地图上是画不出来的，报告与地图也就对不上。

---

## 三、关系落地

| 关系 | 类型 | 落地方式 | 说明 |
| --- | --- | --- | --- |
| `SKILL → SESSION` | 1:N | `SESSION.skill_id` | 一份规范可用于多次分析；`skill_id` 可空表示未绑定版本 |
| `SESSION → ANALYSIS_STEP` | 1:N | `ANALYSIS_STEP.session_id` | 固定 6 条，`(session_id, step_no)` 唯一 |
| `SESSION → THRESHOLD_CONFIG` | 1:1 | `THRESHOLD_CONFIG.session_id` UNIQUE | 建会话时写入一条默认值 |
| `SESSION → ANALYSIS_REPORT` | 1:N | `ANALYSIS_REPORT.session_id` | 可多次生成（阈值变更后重算） |
| `SESSION → POI` | 1:N | `POI.session_id` | 含有效与剔除点位 |
| `SESSION → STREET_SEGMENT` | 1:N | `STREET_SEGMENT.session_id` | 切段后生成 |
| `ANALYSIS_STEP → MCP_CALL_RECORD` | 1:N | `MCP_CALL_RECORD.step_id` | 按步骤回放调用链 |
| `STREET_SEGMENT → POI` | 1:N | `POI.seg_id` | 切段后回填；未切段时为空 |

### 3.1　两个"为连线而设"的外键

ER 图（`harness流程图.png`）中，`SKILL` 与 `SESSION` 之间、`STREET_SEGMENT` 与 `POI` 之间都画了连线（分别标注"加载一份 Skill 规范""包含多个 POI 点位"），但两端的实体框内并没有列出承载这两条关系的外键字段。为了让关系在字段层面也能落地，本项目补了两个外键：

1. **`SESSION.skill_id`** → `SKILL.skill_id`（可空）。用于回答"这次分析用的是哪一版规范"，是版本追溯的锚点。
2. **`POI.seg_id`** → `STREET_SEGMENT.seg_id`（可空）。用于把点位归到街段，是"段密度用了哪些点"的直接依据。

**其余字段与字段名、类型严格对齐 ER 图，不做扩展。** 这两个字段是唯一的两处补充，且都为可空，不改变任何既有语义。

### 3.2　为什么 `POI.seg_id` 允许为空

流程顺序决定了它必然先空后有：S3 清洗产出带坐标的 POI 时还没有街段（S4 才切段），S4 完成后按投影位置回填 `seg_id`。如果设成 NOT NULL，S3 就无法入库，只能把两步揉在一起——那正是状态机要避免的"跳步"。

同理，`is_valid` 允许 `NULL` 也是为了表达"尚未判定"这一中间态。

### 3.3　一对一的实现

`THRESHOLD_CONFIG` 与 `SESSION` 是 1:1。SQLite 没有单独的 1:1 语法，用 `UNIQUE` 约束 `session_id` 实现：应用层插入时若已存在则更新，数据库层保证不会出现第二条。若误插第二条，会直接抛唯一约束错误，而不是静默产生两份互相矛盾的阈值。

---

## 四、六步状态机流程（含异常降级）

```mermaid
flowchart TD
    START(["开始：一次街区业态评估"])
    S1["S1 定位锚定"]
    T1{"坐标已解析且归属校验通过？"}
    HALT["暂停 · 请用户确认"]
    S2["S2 业态采集"]
    T2{"目标业态 ≥ 1 且互补 ≥ 2 类？"}
    D1["标记部分完成 · 降级推进"]
    S3["S3 数据清洗"]
    T3{"全部 POI 有坐标且 is_valid 已判定？"}
    D2["标记数据缺失 · 降级推进"]
    S4["S4 空间分段"]
    T4{"街段已生成且 density / avg_gap 非空？"}
    D3["标记分段失败 · 降级推进"]
    S5["S5 指标计算"]
    T5{"结构指标与三色标签就绪？"}
    R1["轮次达上限 8 · 强制出报告"]
    S6["S6 报告生成"]
    OUT(["输出：报告 / 图层 / 三色街段 / 证据链 / 导出"])
    STOP(["结束"])

    START --> S1
    S1 --> T1
    T1 -->|"否 · 多候选跨区县"| HALT
    HALT --> STOP
    T1 -->|"是"| S2
    S2 --> T2
    T2 -->|"否 · 缺互补业态"| S2
    T2 -->|"否 · 降级"| D1
    D1 --> S3
    T2 -->|"是"| S3
    S3 --> T3
    T3 -->|"否 · 单点补全失败"| S3
    T3 -->|"否 · 降级"| D2
    D2 --> S4
    T3 -->|"是"| S4
    S4 --> T4
    T4 -->|"否 · 重试后仍失败"| D3
    D3 --> S5
    T4 -->|"是"| S5
    S5 --> T5
    T5 -->|"否 · 轮次达上限 8"| R1
    R1 --> S6
    T5 -->|"是"| S6
    S6 --> OUT
    OUT --> STOP
```

三条降级支路的共同点：**不中断流程**，而是给当前步骤打上"部分完成/数据缺失/分段失败"的标记，继续推进，最终在报告的「数据说明」里显式列出缺失项。核心原则是"宁可降级输出并声明，不要卡死，也不要编数据"。

---

## 五、SQLite 建表要点

1. **开外键约束。** SQLite 默认关闭外键检查，每个连接都要执行 `PRAGMA foreign_keys = ON;`，否则 FK 只是注释。建议在 `database.py` 的 `connect` 事件里统一设置。

2. **类型映射。** SQLite 是动态类型，但建表时仍写明确类型便于阅读与迁移：`string → TEXT`、`text → TEXT`、`int → INTEGER`、`float → REAL`、`boolean → INTEGER`（0/1）、`datetime → TEXT`（ISO 8601）、`json → TEXT`（存序列化后的 JSON 字符串）。

3. **时间统一 ISO 8601 字符串**（`2026-11-01T10:32:00+08:00`）。SQLite 没有原生时间类型，用字符串才能在 `ORDER BY` 与范围查询上行为一致。应用层统一按 UTC+8 写入。

4. **JSON 字段不做数据库层解析。** `evidence_ref`、`input_params`、`raw_result`、`poi_detail` 都按 TEXT 存原始 JSON 字符串，读取时 `json.loads`。这样换库（Postgres 的 `jsonb`）时不需要改业务代码，也让"原始返回不裁剪"这条原则在存储层就成立。

5. **建表顺序按依赖关系**：`SKILL → SESSION → STREET_SEGMENT → POI → ANALYSIS_STEP → THRESHOLD_CONFIG → ANALYSIS_REPORT → MCP_CALL_RECORD`。`POI` 依赖 `STREET_SEGMENT`，`STREET_SEGMENT` 只依赖 `SESSION`，因此先建街段再建点位，不构成循环。

6. **索引建议**：

   | 表 | 索引 | 用途 |
   | --- | --- | --- |
   | `ANALYSIS_STEP` | `UNIQUE(session_id, step_no)` | 保证一 session 六条，防重复初始化 |
   | `THRESHOLD_CONFIG` | `UNIQUE(session_id)` | 实现 1:1 |
   | `POI` | `(session_id)`、`(seg_id)`、`(session_id, is_valid)` | 分段统计、清洗统计 |
   | `STREET_SEGMENT` | `(session_id)` | 按会话取街段 |
   | `MCP_CALL_RECORD` | `(step_id)`、`(session_id 经 step 关联)` | 按步骤回放调用链 |
   | `ANALYSIS_REPORT` | `(session_id, generate_time)` | 取最新报告 |

7. **建表片段（可直接参照）**：

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS POI (
    session_id TEXT NOT NULL REFERENCES SESSION(session_id),
    poi_id     TEXT NOT NULL,                    -- 高德 POI id，天然去重
    name       TEXT NOT NULL,
    type       TEXT,
    lng        REAL,
    lat        REAL,
    road       TEXT,
    is_valid   INTEGER,                          -- NULL 未判定 / 1 保留 / 0 剔除
    poi_detail TEXT,                             -- maps_search_detail 原始 JSON
    seg_id     TEXT REFERENCES STREET_SEGMENT(seg_id),
    PRIMARY KEY (session_id, poi_id),            -- 会话隔离：同一 POI 在不同会话各留一份
    CHECK (is_valid IS NULL OR is_valid IN (0, 1))
);

CREATE TABLE IF NOT EXISTS STREET_SEGMENT (
    seg_id     TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES SESSION(session_id),
    start_lng  REAL NOT NULL,
    start_lat  REAL NOT NULL,
    end_lng    REAL NOT NULL,
    end_lat    REAL NOT NULL,
    length     REAL NOT NULL,
    seg_tag    TEXT NOT NULL
               CHECK (seg_tag IN ('待评估', '限制段', '可控段', '引导段')),
    density    REAL,
    avg_gap    REAL
);

-- 以下两表为片段，其余表同样按此风格建；索引须在对应表建好之后执行
CREATE UNIQUE INDEX IF NOT EXISTS ux_threshold_session
    ON THRESHOLD_CONFIG(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_step_session_no
    ON ANALYSIS_STEP(session_id, step_no);
```

8. **数据文件位置**：`DATABASE_URL=sqlite:///./backend/data/qianyu.db`，目录不存在时启动时自动创建。演示前可把一次跑通的库文件复制为 `demo.db`，作为离线演示的缓存数据源——切换只改环境变量，不改代码。
