# 数据与接口契约（Contracts Specification）

本文档定义 **Job Workbench** 公开后端的核心 HTTP 接口契约、18 列 CSV 导出规范、Flow 状态迁移与防过期栅栏，以及 `backend/config/` 范例配置自定义指南。

- **适用契约形态**：FastAPI HTTP + JSON API、SQLite 持久状态机、UTF-8 BOM CSV 导出、TOML 配置契约
- **权威源码位置**：[backend/app/schemas.py](../backend/app/schemas.py)、[backend/app/api/](../backend/app/api/)、[backend/app/config_bundle.py](../backend/app/config_bundle.py)

---

## 1. 核心 HTTP 接口与状态迁移契约

### 1.1 主要 API 端点契约

| 端点 | 方法 | 核心输入 / 参数 | 正常响应语义 | 拒绝 / 保护边界 |
| --- | --- | --- | --- | --- |
| `/api/jobs/batch` | `POST` | `JobBatchRequest`（`jobs: list[JobInput]`） | 按 `sourceJobId -> canonicalUrl -> fingerprint` 去重落库，返回 `received`/`created`/`updated`/`unchanged`/`total`；迟到旧观察（`capturedAt < existing.last_seen_at`）不覆写核心事实、向前取 `min(first_seen_at)`、不写回退快照并计入 `unchanged` | 同 `source` + 同规范 URL 命中另一非空稳定 ID 时先于新鲜度判定抛 `JobIdentityConflict`，整批回滚并返回 `409 job_identity_conflict` |
| `/api/captures` | `POST` | `CaptureBatchRequest`（含 `source`/`endpointKey`/`pageLoadId`/`seq`/`body` 等） | 压缩存储 `RawResponse`，逐条 `SAVEPOINT` 入库（非 DOM 摘要分支同样执行 `observed_at < last_seen_at` 新鲜度保护），并与 `reparse_raw_responses` 复用统一分类：全成功标 `parsed`、一好一坏标 `partial`、全坏（0 成功）标 `failed` | 单条字段缺失或 SQLite 约束失败仅回滚该条 `SAVEPOINT`，在 `raw.parse_error` 与 `capture_anomalies` 保留失败位置；校验非法格式返回 `422` |
| `/api/dashboard/jobs` | `GET` | `view`（`plan` \| `all`）、`days`、`page`、`limit`、`q`、`source`、`priority`、`hasJd`、`outsourcing`、`location`、`experienceMin/Max`、`salaryMin/Max`、`band` | 默认 `view=plan` 仅返计划观察关联岗位，`view=all` 允许无观察合成岗位；返回含 `matchReasons` 与规则版本的列表 | 非法 `location` 返回 `422`；未知筛选值由 FastAPI 参数校验拒绝 |
| `/api/dashboard/jobs.csv` | `GET` | 与 `/api/dashboard/jobs` 共享筛选条件（单次上限 `100,000` 条） | 返回 `text/csv; charset=utf-8`（带 `\ufeff` UTF-8 BOM）与 18 个中文列头 | 同步内存构造，硬上限 `page=1, limit=100_000`（超出部分截断，不分页亦不做流式导出）；文本前缀 `=`/`+`/`-`/`@` 自动前置 `'` 防公式注入 |
| `/api/flows/current` | `GET` | `source`（`SiteSource`） | 返回当前 Flow/Task 状态、风控锁、预算与 `selectionOptions`（`defaultCities` 动态读取 `ConfigBundle.site_scope(source)` 首选启用城市，不硬编码城市名） | 未知 `source` 返回 `422` |
| `/api/flows/preview` | `POST` | `Selection`（`source`/`cities`/`directions`/`preset`） | 编译并估算计划根任务、去重后数量与预期条目 | 未知站点或未启用城市返回 `422` |
| `/api/flows/start-intents` | `POST` | `StartRequest`（`source`/`requestId`/`executorOwnerId` 等） | 注册/复用单站点独占启动声明（`SiteExecutionClaim`） | 与既有运行冲突时返回 `409` |
| `/api/flows/start` | `POST` | `StartRequest` | 创建 `FlowRun`（初始 `execution_epoch=1`）及 `list`/`jd` `TaskRun`；同 `requestId` + 同载荷幂等返回当前状态 | `automation_enabled=false` 返回 `409 automation disabled`；同 `requestId` 改换参数返回 `409 idempotency_mismatch` |
| `/api/flows/{flow_id}/pause` & `/resume` | `POST` | `PauseRequest` / `ResumeRequest`（含 `expectedEpoch`） | 校验 `execution_epoch` 一致后切换状态并递增 `execution_epoch` | 过期 `expectedEpoch` 或冻结能力变化返回 `409` |
| `/api/flows/{flow_id}/tasks/{task_id}` | `POST` | `TaskEvent`（含 `executorOwnerId`/`executionEpoch`/`attempt`/`event`） | 推进列表任务进度或结束状态，所有列表任务完成后自动激活 `jd` 等待任务 | 过期执行绑定返回 `409 stale execution binding`；过期 `attempt` 返回 `409 stale task attempt`；无自然结束证据提交完成返回 `409 natural endpoint has not been proved` |
| `/api/jobs/{job_id}` | `GET` | `job_id: int` | 返回岗位详情 | 不存在返回 `404 Job not found` |

### 1.2 Flow 生命周期与 Epoch / Attempt 栅栏状态机

```mermaid
stateDiagram-v2
    [*] --> RejectedDisabled : "POST /api/flows/start (automation_enabled=false) -> 409"
    [*] --> Running_E1 : "POST /api/flows/start (valid overlay, epoch=1)"
    Running_E1 --> Running_E1 : "Same requestId + same payload -> Idempotent Replay (F01)"
    Running_E1 --> Running_E1 : "Same requestId + diff payload -> 409 idempotency_mismatch (F02)"
    Running_E1 --> Paused_E2 : "POST /pause (execution_epoch++)"
    Paused_E2 --> Running_E3 : "POST /resume (new owner & execution_epoch=3)"
    Running_E3 --> Running_E3 : "Old owner/epoch -> 409 stale execution binding (F03/F04)"
    Running_E3 --> Running_E3 : "Old task attempt -> 409 stale task attempt (F05)"
    Running_E3 --> Running_E3 : "End without capture proof -> 409 natural endpoint unproved (F06)"
    Running_E3 --> Waiting_JD : "POST /api/captures -> list completed, currentTaskId=2 jd waiting (F07)"
```

### 1.3 18 列 CSV 导出契约与导出上限

`jobs_csv()`（见 [backend/app/services/dashboard.py](../backend/app/services/dashboard.py)）固定导出 UTF-8 BOM（`0xEF 0xBB 0xBF`）与以下 18 列：

`站点`、`职位`、`公司`、`匹配档`、`方向`、`分数`、`薪资`、`城市`、`经验`、`计划词`、`层级`、`首次出现`、`最近出现`、`详情链接`、`岗位ID`、`分类规则版本`、`匹配规则版本`、`匹配解释`（JSON 数组）。

- **同步内存导出上限**：[backend/app/api/dashboard.py](../backend/app/api/dashboard.py) 中 `GET /api/dashboard/jobs.csv` 以 `page=1, limit=100_000` 调用查询并在内存中同步拼装完整 CSV 文本后返回（单次上限 **100,000 条**）。超出 100,000 条的匹配记录会被直接截断且不提供分页游标或流式分块传输，适合个人工作台规模；若未来面向更大数据集，需改为流式 `StreamingResponse` 或分页导出。

---

## 2. 错误与拒绝分类（Error Taxonomy）

| 状态码 / 诊断标识 | 所属类别 | 常见诱因 | 是否允许原样盲重放 | 系统保护动作 |
| --- | --- | --- | --- | --- |
| `409 job_identity_conflict` | 确定性业务拒绝 | 同一 `source` + 同规范 URL 出现不同非空 `sourceJobId`（含 URL 正则解出的 ID） | 否，须修正冲突来源 | `session.rollback()` 回滚整批 `batch`，此前同批 `INSERT`/`UPDATE` 不提交 |
| `409 idempotency_mismatch` | 确定性业务拒绝 | 复用同一 `requestId` 调用 `/api/flows/start` 但提交了不同配置参数 | 否，须新建 `requestId` | 事务回滚，保持原 Flow 与 14 张表零变动 |
| `409 stale execution binding` / `stale task attempt` | 并发防过期拒绝 | `pause`/`resume` 递增 `executionEpoch` 或新尝试递增 `attempt` 后旧执行器仍上报事件 | 否，旧执行上下文已作废 | 拒绝写入进度，14 张表前后逐列不变 |
| `409 natural endpoint has not been proved` | 状态证据不足拒绝 | 未收到对应 `RawResponse`/`SearchObservation` 证明自然结束即申请结束列表任务 | 否，须先经 `/api/captures` 入库真实证据 | 拒绝完结任务，保持 14 张表不变 |
| `409 automation disabled` | 安全策略门禁拒绝 | 默认配置 `automation_enabled=false` 下发起 Flow 启动 | 否 | 阻止创建任何 `FlowRun`/`TaskRun` |
| `422 Unprocessable Entity` | Schema / 筛选校验拒绝 | 非法枚举、反向筛选或非当前启用城市/协议参数 | 否，须修正入参 | 请求在路由/服务校验层拦截 |
| `partial` + `rank_gaps`（`200`） | 局部解析/写入故障隔离 | 列表中某条 JSON 缺必填字段或单条 SQLite 约束冲突 | 无需重放成功条目 | 仅回滚故障条目所属 `SAVEPOINT`，保留同页其余岗位并写入 `CaptureAnomaly` |
| `match_score.failed` | 规则配置/评分异常防损 | `score_job` 执行抛错 | 修复规则后可重算 | 当前批次不中断，将岗位匹配 5 字段清空为 `null`（绝不留旧分） |

---

## 3. 合成请求与响应样例

> 以下示例均使用**合成测试数据**，可在 `pytest -q` 与 `python -I -B scripts/offline_flow_demo.py` 中直接复现。

### 3.1 正常输入与变更响应（`POST /api/jobs/batch`）

```json
{
  "jobs": [
    {
      "source": "boss",
      "sourceJobId": "synthetic-s2-main",
      "url": "https://jobs.example/positions/synthetic-s2-main",
      "title": "软件工程师",
      "company": "云纸合成工坊main",
      "city": "杭州",
      "salaryText": "16-24K",
      "salaryMin": 16,
      "salaryMax": 24,
      "experience": "1-3年",
      "capturedAt": "2026-12-04T07:53:29.663002+00:00"
    }
  ]
}
```

```json
{
  "received": 1,
  "created": 0,
  "updated": 1,
  "unchanged": 0,
  "total": 1
}
```

### 3.2 显式身份冲突拒绝（`POST /api/jobs/batch` → `409` 整批回滚）

```json
{
  "detail": {
    "code": "job_identity_conflict",
    "source": "boss",
    "existingJobId": 1,
    "existingSourceJobId": "synthetic-id-target",
    "incomingSourceJobId": "synthetic-id-conflict"
  }
}
```

---

## 4. 范例配置自定义指南（`backend/config/`）

`backend/config/` 共包含 **10 个文件**，其中 8 份由 `ConfigBundle` 在启动前严格校验加载，1 份（`rules.toml`）由 `job_rules` 独立加载，1 份（`README.md`）提供 10 个 `config-ref` 引用锚点。自定义个人画像、城市或岗位类型时，需遵循下表约束：

| 配置文件 | 角色与可定制内容 | 修改必须遵守的校验约束 |
| --- | --- | --- |
| [profile.toml](../backend/config/profile.toml) | 定义方向顺序 `direction_order` 与各方向的 `p0`/`p1`/`p2`/`spare` 检索词 | `direction_order` 须与 `directions.*` 匹配，且与 `unit_values.toml` 的深度配置一致 |
| [match_rules.toml](../backend/config/match_rules.toml) | 定义方向目标档位、信号关键词组（如 `software_terms`）、硬排除标题词、分数映射与阈值 | 严格使用 `TEMPLATE` 白名单键；**禁止**在此文件内写 `location` 或 `hard_exclude.company_flags`（由 `ConfigBundle` 从统一作用域注入） |
| [rules.toml](../backend/config/rules.toml) | 定义外包、猎头/中介、疑似外包标记与优先级词表 | 由 `job_rules.py` 通过 `config_bundle().company_rules` 读取；保持合成或脱敏词表 |
| [sites.toml](../backend/config/sites.toml) | 控制各平台 `enabled` 状态、协议绑定、6 类策略模板名与启用城市 `cities.<key>` | 每个站点必须完整引用 `flow`/`pace`/`jd`/`scope`/`lifecycle`/`risk` 六类模板；启用城市必须同时存在于 `scope` 模板与 `protocols.toml` |
| [policy_templates.toml](../backend/config/policy_templates.toml) | 定义 6 类策略模板参数（支持 `extends` 继承），包括 `automation_enabled`、`scope` 城市/远程词与排除就业标记 | 严禁越过 `guardrails.toml` 中任意 `min`/`max` 安全基线；`jd` 模板字段随 `detail_rate_policy`（`none`/`fixed_stages`/`adaptive`）受严格白名单约束 |
| [protocols.toml](../backend/config/protocols.toml) | 维护各招聘站协议事实、状态码分类与城市代码映射（`city_codes`） | `login_expired_codes`/`rate_limit_codes`/`forced_logout_codes`/`verification_codes`/`known_benign_codes` 之间不可出现交集 |
| [run_plans.toml](../backend/config/run_plans.toml) | 定义 `daily`、`weekly` 预设及其覆盖的优先级列表和 `scope` | 引用的优先级须属于合法集合（`p0`/`p1`/`p2`/`p3`/`spare`） |
| [unit_values.toml](../backend/config/unit_values.toml) | 定义各启用站点的默认与分城市/分关键词采集深度（`core_depth`、`take_ratio`） | 仅针对已配置站点/城市/词定义，由 `validate_unit_configuration` 校验与 `search_cap` 兼容 |
| [guardrails.toml](../backend/config/guardrails.toml) | 声明 29 条不可变 `min`/`max` 安全下限与已批准放宽记录（`D-101`） | `_baseline_digest` 必须匹配代码内锁定的 `APPROVED_BASELINE_DIGEST`；新增放宽只能追加条目且必须能在 [decisions.md](decisions.md) 找到对应 `**D-xxx` 记录 |
| [backend/config/README.md](../backend/config/README.md) | 维护 10 个 `<!-- config-ref: ... -->` 文档锚点与环境边界说明 | 启动时 `_validate_readme` 会逐一解析全部 `config-ref:` 路径，**不可删除或改坏锚点** |
