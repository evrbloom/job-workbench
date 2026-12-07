# Job Workbench

> 面向招聘数据沉淀与确定性筛选的离线可复现工作台：以三层持久化模型、可解释 TOML 规则引擎、单条 SAVEPOINT 局部损坏隔离与 Flow `execution_epoch` 防过期栅栏为核心，零凭据、零真实联网即可本地跑通全链路。

![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/License-MIT-green)
[![CI](https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml)

---

## English Summary

Job Workbench is a deterministic, offline-reproducible FastAPI and SQLite backend for structuring job postings into stable entities (`Job`), substantive field-diff snapshots (`JobSnapshot`), search observations (`SearchObservation`), and compressed raw captures (`RawResponse`). It features hierarchical deduplication with HTTP `409 job_identity_conflict` full-batch rollback, an explainable TOML rule-scoring engine with exception score-clearing, per-item `SAVEPOINT` isolation for partially malformed batches, UTF-8 BOM 18-column CSV export with formula-prefix escaping, and idempotent Flow state transitions guarded by `execution_epoch` and `task_attempt` fencing. All automated demos and tests run against fresh temporary SQLite databases via in-process ASGI `TestClient` with zero real credentials, zero external network access, and zero live scraping.

- **Core Focus**: Deterministic job deduplication, explainable TOML scoring, partial-failure isolation, and concurrency-safe Flow state fencing backed by real SQLite transactions.
- **Run Mode**: Complete source-tree offline execution isolated by `sys.addaudithook` (`backend/app/offline_safety.py`).
- **Jump to**: [Architecture](#architecture) · [Quick Start](#quick-start) · [Verification](#verification)

---

> [!NOTE]
> **半开源范围说明（Public Showcase Scope）**：本仓库为 **Job Workbench** 完整系统中的**核心开源 / 独立离线可运行后端展示模块**。为确保零外部密钥、零个人隐私数据、零真实招聘站点外呼即可完整复现，全部画像、城市与规则词表已替换为通用软件范例配置，且通过进程内 `sys.addaudithook` 强制隔离真实网络与外部路径；Chrome MV3 浏览器扩展、个人真实求职画像与历史真实抓取库保留于私有工程环境，不随 V1 公开或作为本仓库已验证能力。

### 能力与公开边界

| 能力模块 | 当前仓库状态 | 说明与代码边界 |
| --- | --- | --- |
| **三层数据模型、去重与 409 冲突回滚** | ✅ 已公开且可离线运行 | FastAPI + SQLAlchemy/SQLite 27 步迁移、三级去重与 `409 job_identity_conflict` 整批回滚（见 [models/job.py](backend/app/models/job.py)、[job_service.py](backend/app/services/job_service.py)） |
| **可解释规则打档、SAVEPOINT 隔离与 CSV** | ✅ 已公开且可离线运行 | 声明式 TOML 规则打档（`MatchReason`）、异常清空旧分、单条 `SAVEPOINT` 局部损坏隔离与 18 列防公式注入 CSV（见 [match_score.py](backend/app/services/match_score.py)、[capture_ingest.py](backend/app/services/capture_ingest.py)、[dashboard.py](backend/app/services/dashboard.py)） |
| **Flow 幂等启动与防过期状态机** | ✅ 已公开且可离线运行 | Flow 幂等声明、`execution_epoch` / `attempt` 防过期栅栏、只读作用域投影与 29 项监督 `pytest` + 15/32 离线演示（见 [search_execution.py](backend/app/services/search_execution.py)、[execution_claims.py](backend/app/services/execution_claims.py)） |
| **通用示例配置与离线隔离边界** | 🧪 通用示例配置与离线隔离边界 | 个人画像、城市与岗位类型均参数化为 `backend/config/{profile,match_rules,rules,sites}.toml` 范例模板（默认 `automation_enabled=false`）；进程内通过 `sys.addaudithook` 阻断真实外网、外部文件与外部数据库访问（见 [config_bundle.py](backend/app/config_bundle.py)、[offline_safety.py](backend/app/offline_safety.py)） |
| **MV3 浏览器扩展、真实画像与历史数据** | 🔒 保留私有 | React/TypeScript Chrome MV3 扩展（含因果持久化 Service Worker 存储 `causal-storage.ts`、本地执行栅栏 `flow-local-fence.ts` 与多招聘站主动页面适配器）、个人真实求职画像与策略权重、历史真实抓取库与录制均保留私有；另本项目未接入真实 LLM 匹配链路，不将确定性规则档位称为 AI 自动匹配 |

---

## 业务背景与工程定位

招聘聚合与个人岗位筛选面临两类高频工程失真：一是重复抓取与跨页覆盖导致历史薪资、职责变更丢失或身份串台；二是半结构化列表页局部字段缺失、规则配置报错或前端并发重复提交引发整页数据回滚、脏分残留或状态机乱序。

- **解决的核心痛点**：将「实体归并、变更留痕、规则解释、局部容错与执行幂等」收口到受事务与 schema 约束的确定性后端闭环中。
- **为什么需要工程化边界**：配置基线校验、离线进程审计钩子与状态机 epoch 栅栏把「可安全试错的合成验证」与「不可越界的外部副作用」在代码层面硬隔离。

---

<a id="architecture"></a>
## 系统架构与数据流

```mermaid
flowchart LR
    subgraph SyntheticIn["Offline Synthetic Inputs (TestClient ASGI)"]
        In1["Job Batch / Capture Payloads<br/>(Normal, Duplicate, Changed, Partial)"]
        In2["Flow Start / Pause / Resume /<br/>Task Completion Events"]
    end

    subgraph BackendCore["Public Runnable Backend Core (FastAPI + Real Temp SQLite)"]
        direction TB
        Ingest["Ingest & Dedup Pipeline<br/>ID -> Canonical URL -> SHA-256<br/>409 Identity Conflict Rollback"]
        Savepoint["Per-Item SAVEPOINT<br/>begin_nested() Partial Isolation"]
        Rules["Explainable TOML Rules Engine<br/>MatchReason + Exception Clears Stale Score"]
        Flow["Flow Execution State Machine<br/>Idempotency + execution_epoch / attempt Fence"]
        SQLite[("Isolated Temp SQLite<br/>Job / JobSnapshot /<br/>SearchObservation / RawResponse")]
        Out["Dashboard JSON API &<br/>18-Col UTF-8 BOM Safe CSV"]

        Ingest --> Savepoint --> Rules --> SQLite
        Flow --> SQLite
        SQLite --> Out
    end

    subgraph PrivateScope["Private Full-Product Scope (Excluded in V1)"]
        Ext["Chrome MV3 Extension<br/>Causal Service Worker Storage & Site Adapters"]
        LiveSites["Live Job Sites & Personal Profile/DB"]
    end

    In1 --> Ingest
    In2 --> Flow
    Ext -.->|"HTTP Contract Boundary (Not Shipped in V1)"| BackendCore
    LiveSites -.->|"Blocked by sys.addaudithook"| BackendCore
```

更详细的模块边界、单条 `SAVEPOINT` 隔离时序与架构权衡（ADR）见 [docs/architecture.md](docs/architecture.md)。

---

## 核心工程亮点

1. **实体 / 观察 / 快照三层分离与 `409 job_identity_conflict` 整批回滚**
   - **工程挑战**：列表摘要页字段少于详情页，若直接覆盖更新会擦除既有 JD，而同一规范 URL 撞上不同稳定 `sourceJobId` 时若静默合并会污染跨岗位事实。
   - **设计裁定**：分离 `Job`（稳定实体）、`JobSnapshot`（仅实质字段变更写入且保留 `old_values`/`new_values`）、`SearchObservation`（列表观察）与 `RawResponse`（gzip 原文）；`_find_existing` 按 `source_job_id -> canonical_url -> fingerprint` 收敛，遇到不同非空稳定 ID 冲突时立即抛出 `JobIdentityConflict` 并 `session.rollback()` 整批回滚返回 HTTP `409`。
   - **代码与验证**：[models/job.py](backend/app/models/job.py) · [dedup.py](backend/app/services/dedup.py) · [job_service.py](backend/app/services/job_service.py) ｜ 回归测试 [worker_n1_cases.py](tests/worker_n1_cases.py)

2. **声明式可解释规则引擎与规则异常防损**
   - **工程挑战**：仅输出黑盒数字分无法排查命中原因；规则配置异常时若保留历史分数或中断入库，会导致新老岗位评估不一致或丢数据。
   - **设计裁定**：`score_job` 严格按 TOML 规则链（硬排除标题/公司/地点 → 标题信号 → JD 段落信号 → 兜底）产出结构化 `MatchReason`（含 `code`、`terms`、`field`、`section`、`paragraphIndex`）；`apply_match_score` 捕获规则异常并主动将全部匹配字段清空为 `null`，记录 `match_score.failed` 事件而不阻断岗位落库。
   - **代码与验证**：[match_score.py](backend/app/services/match_score.py) · [match_rules.toml](backend/config/match_rules.toml) ｜ 回归测试 [test_s2_synthetic.py](tests/test_s2_synthetic.py)

3. **单条 `SAVEPOINT` 局部损坏隔离与 18 列防公式注入 CSV**
   - **工程挑战**：列表抓取批次中单个条目缺失必填字段或触发数据库约束时，整页回滚会丢失同页有效岗位；导出表格若直接包含 `=`/`+`/`-`/`@` 前缀文本会在 Excel 中触发公式注入风险。
   - **设计裁定**：`apply_parsed_capture` 为每条记录开启独立的 `session.begin_nested()`（SQLite `SAVEPOINT`），单条失败仅记录脱敏诊断（`_safe_database_failure`）并将批次回执标为 `partial` / `rank_gaps`，其余有效岗位正常保留；`jobs_csv` 输出带 UTF-8 BOM 的 18 列 CSV，对危险前缀统一前置单引号转义并与 Dashboard JSON 共享同一筛选查询。
   - **代码与验证**：[capture_ingest.py](backend/app/services/capture_ingest.py) · [dashboard.py](backend/app/services/dashboard.py) ｜ 回归测试 [test_s2_synthetic.py](tests/test_s2_synthetic.py)

4. **Flow 幂等启动、`execution_epoch` / `attempt` 防过期栅栏与配置基线 fail-closed**
   - **工程挑战**：前端重复提交或暂停恢复后残留的旧执行器上下文可能向运行中的 Flow 写入错乱进度；弱校验配置或误读取外部数据库会破坏安全边界。
   - **设计裁定**：`start()` 绑定 `start_request_id` 与载荷哈希实现幂等重放与冲突拒绝（`409 idempotency_mismatch`）；每次 `pause`/`resume` 递增 `execution_epoch` 并校验冻结能力不变性，拒绝过期执行绑定与过期 `task_attempt`；`ConfigBundle` 在应用启动前 fail-closed 校验 8 份 TOML、10 个 `config-ref` 锚点及不可变 `guardrails.toml` SHA-256 基线，`offline_safety.activate()` 以 `sys.addaudithook` 阻断越界文件/网络/子进程/数据库操作。
   - **代码与验证**：[search_execution.py](backend/app/services/search_execution.py) · [execution_claims.py](backend/app/services/execution_claims.py) · [config_bundle.py](backend/app/config_bundle.py) · [offline_safety.py](backend/app/offline_safety.py) ｜ 回归测试 [worker_flow_cases.py](tests/worker_flow_cases.py) · [test_s1_synthetic.py](tests/test_s1_synthetic.py)

---

## 范例配置与可自定义参数

本仓库仅内置通用软件工程合成示例（规则版本 `demo-s1-v1`、启用城市 `hangzhou`、虚构公司标记词），零个人求职偏好与真实企业名单。使用者可按如下结构定制自己的策略参数（修改后须保持键白名单与安全边界校验通过）：

| 配置文件 | 可定制参数示例 | 仓库内置合成范例 | 校验约束说明 |
| --- | --- | --- | --- |
| [backend/config/profile.toml](backend/config/profile.toml) | `direction_order`、`directions.<id>.{p0,p1,p2,spare}` | 仅示例方向 `software`，词表为 `软件工程师`、`后端开发`、`数据库`、`技术文档` | 优先级词表须与 `unit_values.toml` 及 `run_plans.toml` 协同 |
| [backend/config/match_rules.toml](backend/config/match_rules.toml) | `profile.directions`、`profile.rules`、`scores`、`thresholds`、`hard_exclude` | 通用 `software_demo` 规则链（H=100, M=70, boundary=50, L=20, excluded=0） | 不允许在 `match_rules.toml` 硬编码地点与公司标记（由统一作用域注入） |
| [backend/config/rules.toml](backend/config/rules.toml) | `[outsourcing]`、`[staffing_agency]`、`[outsourcing_suspect]`、`[priority]` | `示例外包甲公司`、`示例中介乙公司`、`示例待核实丙公司`、`DEMO_STAFFING` | 独立于 8 份 `ConfigBundle` 文件由 `job_rules.py` 加载 |
| [backend/config/sites.toml](backend/config/sites.toml) | `[sites.<source>.enabled]`、`[sites.<source>.cities.<city>]` | 仅 `boss` 与 `liepin` 启用 `hangzhou`；`job51`/`zhaopin` 关闭 | 启用城市须同时在 `protocols.toml` 城市编码与 `scope` 模板中定义 |

---

## 代表场景与真实输出

> 以下输入输出均来自本仓库 **离线合成数据 + 真实临时 SQLite** 的实测结果（无真实密钥或线上数据）。

| 场景组 | 关键动作 | 实测结果摘要 |
| --- | --- | --- |
| **场景 A：同库连续三步闭环** | `POST /api/jobs/batch` 依次提交创建 → 原样重复 → 薪资变更，随后查 Dashboard 与 CSV | `created=1 -> unchanged=1 -> updated=1`；`stable_job_id=1`，`snapshots=2`，薪资 `12-18K -> 16-24K`，18 列 BOM CSV 同库回读一致 |
| **场景 B：局部损坏与规则防损** | 提交含 3 项（第 2 项缺 `encryptJobId`）的抓取批次；在 `score_job` 注入异常后更新/新建岗位 | 第 2 项单条回滚并记录位置错误，保留 `[1, 3]` 与 `partial / rank_gaps`；规则异常后 2 条岗位均入库且旧分清空为 `null` |
| **场景 C：Flow 防过期栅栏** | 冲突参数重放、pause→resume 后旧绑定/旧 attempt 提交、capture 推进列表结束 | `F02` 返回 `409 idempotency_mismatch`；`F03/F04` 返回 `409 stale execution binding`；`F05` 返回 `409 stale task attempt`；`F07` 推进至 `jd waiting` |

### 场景 A：三步更新快照、规则解释与同库 CSV 回读

- **状态计数与快照变更实测输出**（来源：[test_s2_synthetic.py](tests/test_s2_synthetic.py)）：

```json
{
  "stable_job_id": 1,
  "source_job_id": "synthetic-s2-main",
  "first": {
    "received": 1,
    "created": 1,
    "updated": 0,
    "unchanged": 0,
    "total": 1
  },
  "repeat": {
    "received": 1,
    "created": 0,
    "updated": 0,
    "unchanged": 1,
    "total": 1
  },
  "updated": {
    "received": 1,
    "created": 0,
    "updated": 1,
    "unchanged": 0,
    "total": 1
  },
  "changes": {
    "fields": [
      "salary_max",
      "salary_min",
      "salary_text"
    ],
    "old": {
      "salary_max": 18.0,
      "salary_min": 12.0,
      "salary_text": "12-18K"
    },
    "new": {
      "salary_max": 24.0,
      "salary_min": 16.0,
      "salary_text": "16-24K"
    }
  },
  "final": {
    "jobs": 1,
    "snapshots": 2,
    "observations": 0,
    "captureCount": 3
  }
}
```

- **规则解释与 18 列 UTF-8 BOM CSV 回读摘要**（`bom_hex: "efbbbf"`，`parser: "csv.DictReader"`）：

```json
{
  "rules": [
    {
      "code": "demo.title.software",
      "message": "标题含示例软件信号",
      "terms": [
        "软件工程师"
      ],
      "field": "title",
      "section": "title",
      "paragraphIndex": null
    }
  ],
  "csv_row_sample": {
    "站点": "boss",
    "职位": "软件工程师",
    "公司": "云纸合成工坊main",
    "匹配档": "H",
    "方向": "软件",
    "分数": "100",
    "薪资": "16-24K",
    "城市": "杭州",
    "经验": "1-3年",
    "计划词": "",
    "层级": "",
    "详情链接": "https://jobs.example/positions/synthetic-s2-main",
    "岗位ID": "1",
    "分类规则版本": "demo-s1-v1",
    "匹配规则版本": "demo-s1-v1"
  }
}
```

### 场景 B：3 项局部损坏隔离与规则异常防损

- **局部损坏批次回执**（3 项中第 2 项缺失 `encryptJobId`，仅回滚第 2 项 `SAVEPOINT`）：

```json
{
  "api": {
    "received": 1,
    "stored": 1,
    "duplicates": 0,
    "parsed": 0,
    "partial": 1,
    "failed": 0,
    "jobsCreated": 2,
    "jobsUpdated": 0
  },
  "valid_ranks": [
    1,
    3
  ],
  "valid_positions": [
    1,
    3
  ],
  "errors": [
    {
      "position": 2,
      "rawResponseId": 1,
      "reason": "ValueError: missing required BOSS field: encryptJobId"
    }
  ],
  "raw_status": "partial",
  "run_status": "partial",
  "stop_reason": "rank_gaps",
  "batch_item_count": 3,
  "unique_jobs": 2
}
```

- **规则异常清空旧分输出**（`score_job` 抛出异常后，原有 `H/100` 岗位清空为 `null` 而非保留过期旧分）：

```json
{
  "injected_at": "score_job only; real batch/service/persistence path",
  "total": 2,
  "retained_old_score": false,
  "error_events": [
    "match_score.failed",
    "match_score.failed"
  ],
  "updated_existing_job_match": {
    "id": 1,
    "salaryText": "18-26K",
    "matchBand": null,
    "matchDirection": null,
    "matchScore": null,
    "matchReasons": null,
    "matchRuleVersion": null
  }
}
```

### 场景 C：Flow 防过期栅栏与 Capture 推进

- **过期事件拒绝与 `F07` 推进摘要**（来源：[worker_flow_cases.py](tests/worker_flow_cases.py)）：

```json
{
  "F02_idempotency_mismatch": {
    "http_status": 409,
    "response": {
      "detail": "idempotency_mismatch"
    },
    "tables_equal_before_after": true
  },
  "F03_F04_stale_binding": {
    "http_status": 409,
    "response": {
      "detail": "stale execution binding"
    },
    "old_epoch": 1,
    "current_epoch": 3,
    "tables_equal_before_after": true
  },
  "F05_stale_attempt": {
    "http_status": 409,
    "response": {
      "detail": "stale task attempt"
    },
    "tables_equal_before_after": true
  },
  "F07_capture_advance": {
    "final_flow_status": "waiting",
    "list_task": {
      "status": "completed",
      "coverage": "complete"
    },
    "jd_task": {
      "status": "waiting"
    }
  }
}
```

> **为什么这样处理**：所有拒绝响应均先于持久化或依托事务/SAVEPOINT 回滚执行，确保失效请求不改写事实表；`rule_failure` 清空旧分避免薪资/JD 变化后继续展示错误的旧匹配档位。

---

<a id="quick-start"></a>
## 快速开始（Quick Start）

> 本仓库以**完整源码目录运行**，必须保留 `backend/config/`、`backend/app/static/` 与 `docs/decisions.md`；不提供独立 wheel 构建或外部 `uvicorn` 监听服务启动方式，也不会自动加载 `.env`。首次安装依赖需联网，安装完成后全部测试与演示均在进程内离线运行。

### 1. 运行前提
- `Python 3.11+`（当前已验证环境为 `Python 3.13.7`）
- 无需 API Key、浏览器、外部数据库或 `.env`

### 2. 创建虚拟环境并安装依赖

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --no-cache-dir -r requirements-dev.txt
```

配置说明：[.env.example](.env.example) 仅包含安全边界注释，复制为 `.env` 不会改变运行行为；所有安全入口会在导入应用前清理继承的 `JOB_HUNTER_*`、`DATABASE_URL` 与代理环境变量。

### 3. 运行静态检查与标准 pytest 套件

```bash
ruff check --no-cache .
ruff format --check --no-cache .
pytest -q
```

### 4. 运行离线业务演示与 Flow 状态机演示

```bash
python -I -B scripts/offline_demo.py
python -I -B scripts/offline_flow_demo.py
```

### 5. 清理临时运行产物

```bash
rm -rf .offline-runs
```

---

<a id="verification"></a>
## 验证范围与测试矩阵

> 以下三套验证入口按各自原生口径独立统计，不跨口径相加，也不将两次目录执行（仓库根目录与 `backend/`）累加计数。

| 验证入口 | 原生通过统计 | 核心覆盖场景 | 测试实现文件 |
| --- | --- | --- | --- |
| `pytest -q`（根及 `backend/` 一致） | `29 passed`（`0 failed / 0 error / 0 skipped`） | 6 个监督核心场景 + 14 个身份冲突/重解析/契约用例 + 9 个监督协议单测 | [test_offline_supervision.py](tests/test_offline_supervision.py)、[test_supervisor_protocol.py](tests/test_supervisor_protocol.py)、[worker_n1_cases.py](tests/worker_n1_cases.py) |
| `python -I -B scripts/offline_demo.py` | `15 PASS / 0 FAIL / 0 SKIP`（含 48 行筛选矩阵） | 边界/配置/迁移（8 项）+ 三步变更快照、Dashboard/CSV 18 列同库核对、48 行筛选、规则异常防损、局部损坏与 CSV 转义（7 项） | [test_s1_synthetic.py](tests/test_s1_synthetic.py)、[test_s2_synthetic.py](tests/test_s2_synthetic.py) |
| `python -I -B scripts/offline_flow_demo.py` | `32 PASS / 0 FAIL / 0 ERROR / 0 SKIP` | Flow 幂等/过期 epoch/attempt/无证据拒绝与 capture 推进（8 项）+ 配置装配拒绝（21 项）+ 投影契约（1 项）+ 混合作用域查询（2 项） | [worker_flow_cases.py](tests/worker_flow_cases.py) |

- **当前已验证范围**：完整真实 FastAPI 路由、SQLAlchemy ORM、27 步 SQLite schema 迁移、规则引擎、CSV 导出与 Flow 状态机在隔离临时 SQLite 库中的进程内执行；远端 GitHub Actions `Offline CI`（[ci.yml](.github/workflows/ci.yml)，`ubuntu-latest` / Python 3.13）已实跑通过（见 https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml ；详见 [docs/verification.md](docs/verification.md)）。
- **尚未覆盖 / 未纳入边界**：
  - 浏览器真实渲染 [backend/app/static/dashboard.html](backend/app/static/dashboard.html) 的交互界面；
  - 私有 Chrome MV3 扩展与真实招聘站点的在线采集、风控响应及长生命周期联调；
  - 外部 `uvicorn` 监听服务部署；
  - `starlette==1.6.0` 与 `httpx==0.28.1` 组合在 `TestClient` 导入时触发的 `StarletteDeprecationWarning`（已在 `docs/verification.md` 原样留证，不全局屏蔽）。

---

## 项目结构与深度文档

```text
job-workbench/
├── .github/workflows/ci.yml        # GitHub Actions 离线 CI（ubuntu-latest, Python 3.13）
├── .env.example                    # 纯注释离线环境变量边界说明
├── .gitignore
├── .python-version                 # 3.13.7
├── CHANGELOG.md
├── LICENSE                         # MIT License
├── README.md
├── conftest.py                     # 根/backend 统一 pytest 监督夹具（主进程零 app 导入）
├── pytest.ini
├── requirements-dev.txt            # 跨平台直接依赖锁表（7 项）
├── ruff.toml
├── backend/
│   ├── pyproject.toml
│   ├── app/                        # FastAPI 路由、SQLAlchemy 模型、27 步迁移、核心服务与离线安全边界
│   │   ├── api/
│   │   ├── models/
│   │   ├── services/
│   │   ├── sources/
│   │   └── static/dashboard.html
│   └── config/                     # 9 份通用示例 TOML 配置 + README.md（含 10 个 config-ref 锚点）
├── docs/
│   ├── architecture.md             # 模块边界、SAVEPOINT 时序图、4 项 ADR 与源码导航
│   ├── contracts.md                # HTTP/409/422/CSV 契约、Flow 状态图与范例配置定制指南
│   ├── decisions.md                # D-093 / D-101 安全基线依据摘要
│   └── verification.md             # 真实 vs 模拟边界、复现命令、三套基线结果与已知警告
├── scripts/                        # 6 个隔离离线入口与监督辅助脚本
└── tests/                          # 2 个 pytest 监督测试 + 4 个隔离合成用例模块
```

| 文档 | 内容摘要 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 模块边界、单条 `SAVEPOINT` 局部隔离时序图、4 项核心架构决策（ADR）与源码导航 |
| [docs/contracts.md](docs/contracts.md) | 核心 HTTP API 与 409/422/CSV 契约、Flow 状态机图及 10 份示例配置定制指南 |
| [docs/verification.md](docs/verification.md) | 离线/在线验证边界、完整复现步骤、三套基线统计与 `StarletteDeprecationWarning` 留证 |
| [docs/decisions.md](docs/decisions.md) | `ConfigBundle` 安全基线校验所需的 `D-093` / `D-101` 决策摘要 |
| [backend/config/README.md](backend/config/README.md) | 10 份配置资源职责、`config-ref` 锚点及源码目录运行说明 |
| [CHANGELOG.md](CHANGELOG.md) | 公开能力演进摘要 |

---

## 已知边界与演进方向

### 当前已知边界
- `backend/pyproject.toml` 仅声明包发现规则而未配置静态资源与 `backend/config/` 打包元数据，当前仅支持完整源码目录运行，不直接构建独立发行 wheel。
- `offline_demo` / `offline_flow_demo` 的隔离边界（`sys.addaudithook`）旨在防范可信代码的误外呼与误写外部库，不替代操作系统级容器沙箱。
- `TestClient` 依赖组合（`starlette==1.6.0` + `httpx==0.28.1`）在 worker 标准错误中输出 `StarletteDeprecationWarning`，未盲目升级或屏蔽。

### 后续演进方向
- 若需发布独立 Python 包，可补全 `pyproject.toml` 资源打包与可配置外部存储适配器接口。
- 评估将 `TestClient` 升级至兼容 `httpx2` 或原生 ASGI 传输层，消除已知弃用警告。

---

## 工程协作与许可说明

**Engineering & AI Workflow Note**：本项目核心领域的三层数据模型、身份冲突与 `SAVEPOINT` 隔离策略、确定性规则边界、Flow 防过期栅栏以及自动化验收用例均由作者主导设计与裁定；开发过程中结合 AI 编码助手加速局部模块实现、重复性测试夹具编写与公开文档整理，所有合入公开仓库的代码均经过作者人工审查及本地测试闭环验证。

- **License**：本项目公开原创代码采用 [MIT License](LICENSE) 开源。
