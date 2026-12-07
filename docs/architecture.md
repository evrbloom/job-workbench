# 架构设计与工程权衡（Architecture & Design Trade-offs）

本文档说明 **Job Workbench** 公开核心的模块分层、单条 `SAVEPOINT` 局部损坏隔离与规则防损时序、以及关键架构决策（ADR）背后的工程取舍。

---

## 1. 模块边界（Public Core vs. Config & Audit Guard vs. Excluded）

| 分层 | 包含模块 / 目录 | 职责与执行边界 |
| --- | --- | --- |
| **公开核心域（Public Backend Core）** | [backend/app/api/](../backend/app/api/)、[backend/app/models/](../backend/app/models/)、[backend/app/services/](../backend/app/services/)、[backend/app/sources/](../backend/app/sources/)、[backend/app/schema_migrations.py](../backend/app/schema_migrations.py) | 真实执行的 HTTP 路由、SQLAlchemy ORM 与 27 步迁移、三级身份去重与 `409` 冲突回滚、可解释 TOML 规则打档、单条 `SAVEPOINT` 局部隔离、Dashboard/CSV 导出与 Flow `execution_epoch` 状态机 |
| **通用示例配置与离线隔离边界（Example Config & Audit Guard）** | [backend/config/](../backend/config/)、[backend/app/config_bundle.py](../backend/app/config_bundle.py)、[backend/app/offline_safety.py](../backend/app/offline_safety.py)、[docs/decisions.md](decisions.md) | 参数化的通用软件示例配置（默认 `automation_enabled=false`）；启动前 `ConfigBundle` fail-closed 校验 + 进程级 `sys.addaudithook` 阻断真实网络、子进程与外部路径 |
| **未公开 / 私有边界（Excluded Private Scope）** | Chrome MV3 浏览器扩展、个人求职策略配置、历史抓取数据库与录制（不随本仓库公开） | 私有端通过 HTTP 契约对接后端：包含因果持久化 Service Worker 存储（`causal-storage.ts`）、本地执行栅栏（`flow-local-fence.ts`）、持久化发送队列（`capture-queue.ts`）与站点页面适配器；公开展示版不包含主动页面采集能力，也未接入任何真实 LLM 匹配链路 |

---

## 2. 双入口事务语义与局部损坏隔离流程

公开入库链路明确拆分为两条独立事务路径，绝不混淆「整批原子拒绝」与「单条局部容错」：

- **分支 A（`POST /api/jobs/batch` — 结构化批次入库）**：单事务内按 `source_job_id -> canonical_url -> fingerprint` 去重；若命中不同非空稳定 ID 冲突，立即 `session.rollback()` 整批回滚并返回 HTTP `409 job_identity_conflict`；若 `capturedAt < existing.last_seen_at`（迟到旧观察），保持实体核心事实不回退、向前修正 `first_seen_at` 并计入 `unchanged`。
- **分支 B（`POST /api/captures` 与 `reparse_raw_responses` — 平台原始响应摄取与重解析）**：先压缩留存 `RawResponse`，随后在 `apply_parsed_capture` 中为每条岗位开启独立 `session.begin_nested()`（SQLite `SAVEPOINT`）；单条解析或数据库写入失败仅回滚该条并记录位置诊断，由共享分类器 `_classify_apply_outcome` 统一判定 `parsed`（全成功）、`partial`（一好一坏）或 `failed`（全坏）。

```mermaid
sequenceDiagram
    autonumber
    participant Client as "Offline TestClient"
    participant API as "FastAPI (POST /api/captures)"
    participant Rule as "Explainable TOML Rule Engine"
    participant DB as "Real Temp SQLite"

    Client->>API: "Submit 3-item capture batch (item #2 malformed or write fails)"
    API->>DB: "Persist gzipped RawResponse"
    loop "For each parsed item (1..3)"
        API->>DB: "BEGIN SAVEPOINT (session.begin_nested)"
        alt "Item #2 missing required field or SQLAlchemyError"
            API->>DB: "ROLLBACK TO SAVEPOINT (item #2 only)"
            Note over API: "Record position=2 & sanitized error in CaptureAnomaly & parse_error"
        else "Valid item (#1, #3)"
            Note over API: "Freshness guard skips stale summary overwrite when observed_at < last_seen_at"
            API->>Rule: "apply_match_score() via ConfigBundle"
            alt "Rule config/scoring throws exception"
                Note over Rule: "Clear match fields to null (never keep stale score) & log match_score.failed"
            else "Rule succeeds"
                Note over Rule: "Attach band, score, rule_version & field-level MatchReason"
            end
            API->>DB: "Release item SAVEPOINT (preserve ranks [1, 3] & snapshot diff)"
        end
    end
    API-->>Client: "Classify outcome: partial (succeeded > 0) or failed (succeeded == 0)"
```

### 关键不变量（Invariants）
1. **稳定身份冲突整批回滚 & 迟到观察不回退**：在 `POST /api/jobs/batch` 中，只要同一 `source` 下规范 URL 命中具有不同非空 `sourceJobId` 的既有岗位，即抛出 `JobIdentityConflict` 并执行整批 `session.rollback()`；新鲜度判断严格排在身份冲突校验之后，迟到旧观察（`capturedAt < last_seen_at`）绝不覆写实体核心事实或生成倒挂快照（见 [backend/app/services/job_service.py](../backend/app/services/job_service.py)）。
2. **局部写入隔离、重解析口径统一与汇总页不擦除详情**：在 `apply_parsed_capture` 中每条记录独占一个 `session.begin_nested()` `SAVEPOINT`，单条失败不连累同页有效岗位；首次摄取与 `reparse_raw_responses` 复用同一 `_classify_apply_outcome` 分类器，区分 `partial`（一好一坏）与 `failed`（全坏）并保留失败位置；`_payload_values` 过滤空值字段，确保列表摘要页绝不覆盖已有 JD 详情（见 [backend/app/services/capture_ingest.py](../backend/app/services/capture_ingest.py)）。
3. **规则故障零脏分残留**：`apply_match_score` 捕获任何规则或配置异常后主动写入 `_empty_values()`（全 `null`），而非保留已过时的历史档位（见 [backend/app/services/match_score.py](../backend/app/services/match_score.py)）。

---

## 3. 核心设计权衡（Architecture Decision Records）

### ADR-01：实体 / 观察 / 快照三层数据模型与 `409` 显式身份冲突保护

- **背景与问题**：同一岗位会在不同搜索词、不同分页和详情补采中被反复捕获。直接按 URL 覆盖更新会丢失历史薪资变动轨迹；而对同 URL 不同显式 `sourceJobId` 静默归并则会造成实体串台。
- **最终选择**：建立 `Job`（稳定实体）、`JobSnapshot`（仅在实质字段变化时写入，记录 `changed_fields`/`old_values_json`/`new_values_json`）、`SearchObservation`（绑定某次 `SearchRun` 的列表位置观察）与 `RawResponse`（gzip 压缩原文）四张核心事实表；`_find_existing` 按 `source_job_id -> canonical_url -> fingerprint`（仅缺 ID 时启用）收敛，发现显式稳定 ID 冲突时抛出 `JobIdentityConflict`（HTTP `409` + 整批回滚）。
- **放弃的备选方案**：放弃「按 URL 覆盖并直接沿用旧 `source_job_id`」的宽松归并策略，以及「每次重复抓取都盲写全量快照」的膨胀式存储方案。
- **代价与剩余边界**：整批回滚会拒绝同一 batch 中的合法前序项（要求调用方在修正冲突项后重试）；历史已存在的无 `source_job_id` 记录仍支持首次带入稳定 ID 的补全路径。
- **代码与验证依据**：[backend/app/models/job.py](../backend/app/models/job.py)、[backend/app/services/dedup.py](../backend/app/services/dedup.py)、[backend/app/services/job_service.py](../backend/app/services/job_service.py) ｜ [tests/worker_n1_cases.py](../tests/worker_n1_cases.py)

### ADR-02：抓取批次逐条 `SAVEPOINT` 隔离与脱敏数据库诊断

- **背景与问题**：单次列表抓取包含多条结构松散的平台 JSON，若第 2 条缺失关键标识字段或触发 SQLite 约束异常，全事务回滚会丢弃第 1、3 条有效岗位；直接把原始 SQLite 异常文本返回接口又可能泄露行数据或 SQL 片段。
- **最终选择**：`apply_parsed_capture` 为每条记录开启独立的 `session.begin_nested()`（SQLite `SAVEPOINT`），捕获 `ParsedItemFailure` 与 `SQLAlchemyError` 并仅记录位置序号、约束列名正则白名单结果（`_safe_database_failure`）与异常类型，批次状态记为 `partial` 与 `rank_gaps`。
- **放弃的备选方案**：放弃「单事务到底、遇错整页回滚」以及「先落库再异步事后清洗」的两段式方案。
- **代价与剩余边界**：每次逐条 `SAVEPOINT` 会引入轻微 SQLite 嵌套事务开销，在单页几十条的列表批处理规模下可忽略不计。
- **代码与验证依据**：[backend/app/services/capture_ingest.py](../backend/app/services/capture_ingest.py) ｜ [tests/test_s2_synthetic.py](../tests/test_s2_synthetic.py)

### ADR-03：声明式可解释 TOML 规则引擎与异常清空旧分防损

- **背景与问题**：求职筛选需要清楚追溯「为什么命中 H 档、命中了哪一段的哪个词」；同时当职位内容发生更新但规则文件或打档过程出现异常时，如果保留上一次的旧分数，会导致「新薪资/新 JD 配旧高分」的静默误导。
- **最终选择**：使用声明式 TOML 规则链（`hard_exclude_title` → `hard_exclude_company` → `hard_exclude_location` → `title_direction` → `jd_direction` → `fallback`）计算档位与分值，输出带 `code`、`terms`、`field`、`section`、`paragraphIndex` 的 `MatchReason` 列表；`apply_match_score` 捕获局部异常时强制写回全 `null` 并记录 `match_score.failed`。
- **放弃的备选方案**：放弃把匹配逻辑硬编码进 Python 分支，也拒绝在展示仓接入未经离线约束的黑盒外部 LLM 打分。
- **代价与剩余边界**：规则表达式受限于预设规则原语（关键词组、段落统计与硬排除），无法覆盖复杂语义推理；异常发生后需要修复配置并执行重算恢复分数。
- **代码与验证依据**：[backend/app/services/match_score.py](../backend/app/services/match_score.py)、[backend/config/match_rules.toml](../backend/config/match_rules.toml) ｜ [tests/test_s2_synthetic.py](../tests/test_s2_synthetic.py)

### ADR-04：`ConfigBundle` fail-closed 基线锁、进程级审计边界与 Flow `execution_epoch` 栅栏

- **背景与问题**：离线演示仓不能因缺失配置文件或环境变量继承而静默回退到外部真实库或触发外网连接；同时 Flow 状态机需要防御并发重复启动与暂停/恢复后残留的过期执行请求。
- **最终选择**：
  1. `load_config_bundle()` 在应用创建前校验 8 份 TOML 键白名单、10 个 `config-ref` 文档锚点、`guardrails.toml` 基线 SHA-256 摘要（`APPROVED_BASELINE_DIGEST`）及 `docs/decisions.md` 放宽依据，任一不符立即 fail-closed；
  2. `offline_safety.activate()` 在导入 `app.main` 前清洗继承环境并注册 `sys.addaudithook`，拒绝一切非授权路径读写、外部 SQLite、socket/DNS 及子进程；
  3. `search_execution.py` 通过 `SiteExecutionClaim` + `start_request_hash` 实现幂等启动与冲突 `409`，通过递增 `execution_epoch` 和校验 `task_attempt` 拒绝过期事件，`search_jd.observed_scope()` 将 V2 冻结计划查询与遗留 legacy 分支隔离。
- **放弃的备选方案**：放弃仅靠文档约定「不要联网」的软约束，也放弃依赖外部环境变量开关跳过配置校验。
- **代价与剩余边界**：`sys.addaudithook` 用于拦截受信任代码误操作，不能替代操作系统级容器隔离；`ConfigBundle` 的强资源依赖要求运行环境保留完整源码树（含 `backend/config/` 与 `docs/decisions.md`）。
- **代码与验证依据**：[backend/app/config_bundle.py](../backend/app/config_bundle.py)、[backend/app/offline_safety.py](../backend/app/offline_safety.py)、[backend/app/services/search_execution.py](../backend/app/services/search_execution.py)、[backend/app/services/search_jd.py](../backend/app/services/search_jd.py) ｜ [tests/test_s1_synthetic.py](../tests/test_s1_synthetic.py)、[tests/worker_flow_cases.py](../tests/worker_flow_cases.py)

---

## 4. 源码导航

| 关注点 | 推荐阅读文件 | 说明 |
| --- | --- | --- |
| **应用组装与离线边界** | [backend/app/main.py](../backend/app/main.py)、[backend/app/db.py](../backend/app/db.py)、[backend/app/offline_safety.py](../backend/app/offline_safety.py) | FastAPI `lifespan`、27 步自动迁移触发与强制合成库路径校验 |
| **配置闭包与安全基线** | [backend/app/config_bundle.py](../backend/app/config_bundle.py)、[backend/app/services/unit_configuration.py](../backend/app/services/unit_configuration.py) | 8 份 TOML 加载、`guardrails.toml` 摘要校验与 Flow 五处白名单绑定 |
| **实体去重与冲突回滚** | [backend/app/models/job.py](../backend/app/models/job.py)、[backend/app/services/dedup.py](../backend/app/services/dedup.py)、[backend/app/services/job_service.py](../backend/app/services/job_service.py) | 三层表结构、URL 规范化、指纹收敛与 `JobIdentityConflict` |
| **批次摄入与 SAVEPOINT** | [backend/app/services/capture_ingest.py](../backend/app/services/capture_ingest.py)、[backend/app/sources/registry.py](../backend/app/sources/registry.py) | gzip 原文归档、站点解析器分发、逐条嵌套事务与脱敏错误统计 |
| **规则引擎与 CSV 导出** | [backend/app/services/match_score.py](../backend/app/services/match_score.py)、[backend/app/services/job_rules.py](../backend/app/services/job_rules.py)、[backend/app/services/dashboard.py](../backend/app/services/dashboard.py) | TOML 规则打档、异常清空旧分、同库 Dashboard 筛选与 18 列防公式注入 CSV |
| **Flow 执行与作用域投影** | [backend/app/api/flows.py](../backend/app/api/flows.py)、[backend/app/services/search_execution.py](../backend/app/services/search_execution.py)、[backend/app/services/search_jd.py](../backend/app/services/search_jd.py) | 幂等启动、`pause`/`resume` 递增 epoch、待补队列与 V2/legacy 作用域隔离 |
