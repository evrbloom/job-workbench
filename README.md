# Job Workbench

> 面向招聘数据沉淀与确定性筛选的离线可复现工作台：以三层持久化模型、迟到观察新鲜度保护、可解释 TOML 规则引擎、单条 `SAVEPOINT` 局部损坏隔离与 Flow `execution_epoch` 防过期栅栏为核心，零凭据、零真实联网即可本地跑通全链路。

![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/License-MIT-green)
[![CI](https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml)

---

## English Summary

Job Workbench is a deterministic, offline-reproducible FastAPI and SQLite backend for structuring job postings into stable entities (`Job`), substantive field-diff snapshots (`JobSnapshot`), search observations (`SearchObservation`), and compressed raw captures (`RawResponse`). It splits ingestion into two explicit transaction paths—`POST /api/jobs/batch` (hierarchical deduplication, late-observation freshness protection, and HTTP `409 job_identity_conflict` full-batch rollback) and `POST /api/captures` (gzip raw archival, per-item `SAVEPOINT` isolation, and unified `parsed`/`partial`/`failed` accounting shared with reparse)—paired with an explainable TOML rule-scoring engine, UTF-8 BOM 18-column CSV export, and idempotent Flow state fencing (`execution_epoch` / `task_attempt`). All demos and tests run against fresh temporary SQLite databases via in-process ASGI `TestClient` with zero real credentials, zero external network access, and zero live scraping.

- **Core Focus**: Deterministic job deduplication with freshness guards, strict salary normalization, per-item `SAVEPOINT` partial-failure isolation, explainable TOML scoring, and concurrency-safe Flow state fencing backed by real SQLite transactions.
- **Run Mode**: Complete source-tree offline execution isolated by `sys.addaudithook` (`backend/app/offline_safety.py`).
- **Jump to**: [Architecture](#architecture) · [Quick Start](#quick-start) · [Verification](#verification)

---

> [!NOTE]
> **半开源范围说明（Public Showcase Scope）**：本仓库为 **Job Workbench** 完整系统中的**核心开源 / 独立离线可运行后端展示模块**。为确保零外部密钥、零个人隐私数据、零真实招聘站点外呼即可完整复现，全部画像、城市与规则词表已替换为通用软件范例配置，且通过进程内 `sys.addaudithook` 强制隔离真实网络与外部路径；Chrome MV3 浏览器扩展、个人真实求职画像与历史真实抓取库保留于私有工程环境，不随 V1 公开或作为本仓库已验证能力。

### 能力与公开边界

| 能力模块 | 当前仓库状态 | 说明与代码边界 |
| --- | --- | --- |
| **三层数据模型、新鲜度保护与 409 回滚** | ✅ 已公开且可离线运行 | FastAPI + SQLite 27 步零预设数据迁移、三级去重、迟到旧观察防回退与 `409 job_identity_conflict` 整批回滚（见 [models/job.py](backend/app/models/job.py)、[job_service.py](backend/app/services/job_service.py)） |
| **可解释规则、SAVEPOINT 隔离与安全 CSV** | ✅ 已公开且可离线运行 | 严格千分位薪资解析、声明式 TOML 打档与异常清旧分、单条 `SAVEPOINT` 局部隔离（首次摄取与重解析统一 `parsed`/`partial`/`failed`）与 18 列防公式注入 CSV（见 [salary.py](backend/app/services/salary.py)、[match_score.py](backend/app/services/match_score.py)、[capture_ingest.py](backend/app/services/capture_ingest.py)、[dashboard.py](backend/app/services/dashboard.py)） |
| **Flow 幂等启动与防过期状态机** | ✅ 已公开且可离线运行 | Flow 幂等声明、`execution_epoch` / `attempt` 防过期栅栏、动态首选城市投影与 33 项监督 `pytest` + 15/32 离线演示（见 [search_execution.py](backend/app/services/search_execution.py)、[api/search_execution.py](backend/app/api/search_execution.py)、[execution_claims.py](backend/app/services/execution_claims.py)） |
| **通用示例配置与离线隔离边界** | 🧪 通用示例配置与离线隔离边界 | 个人画像、城市与岗位类型均参数化为 `backend/config/{profile,match_rules,rules,sites}.toml` 范例模板（默认 `automation_enabled=false`）；进程内通过 `sys.addaudithook` 阻断真实外网、外部文件与外部数据库访问（见 [config_bundle.py](backend/app/config_bundle.py)、[offline_safety.py](backend/app/offline_safety.py)） |
| **MV3 浏览器扩展、真实画像与历史数据** | 🔒 保留私有 | React/TypeScript Chrome MV3 扩展（含因果持久化 Service Worker 存储 `causal-storage.ts`、本地执行栅栏 `flow-local-fence.ts` 与多招聘站主动页面适配器）、个人真实求职画像与策略权重、历史真实抓取库与录制均保留私有；本项目未接入真实 LLM 匹配链路 |

---

<a id="architecture"></a>
## 系统架构与双分支事务流

```mermaid
flowchart LR
    subgraph SyntheticIn["Offline Synthetic Inputs (TestClient ASGI)"]
        InBatch["POST /api/jobs/batch<br/>Structured Job Batches"]
        InCapture["POST /api/captures<br/>Raw Platform Payloads"]
        InFlow["POST /api/flows/*<br/>Start / Pause / Resume / Task Events"]
    end

    subgraph BackendCore["Public Runnable Backend Core (FastAPI + Real Temp SQLite)"]
        direction TB
        BranchA["Branch A: Batch Upsert (job_service.py)<br/>ID -> Canonical URL -> Fingerprint<br/>Freshness Guard + 409 Full-Batch Rollback"]
        BranchB["Branch B: Capture Ingest & Reparse (capture_ingest.py)<br/>RawResponse Gzip + Per-Item SAVEPOINT<br/>Unified parsed / partial / failed Isolation"]
        Rules["Explainable TOML Rules & Strict Salary Parser<br/>MatchReason + Exception Clears Stale Score"]
        Flow["Flow Execution State Machine<br/>Idempotency + execution_epoch / attempt Fence"]
        SQLite[("Isolated Temp SQLite (27 Migrations, 0 Seed Rows)<br/>Job / JobSnapshot / SearchObservation / RawResponse")]
        Out["Dashboard JSON API &<br/>18-Col UTF-8 BOM Safe CSV (<=100k rows)"]

        BranchA --> Rules --> SQLite
        BranchB --> Rules
        Flow --> SQLite
        SQLite --> Out
    end

    subgraph PrivateScope["Private Full-Product Scope (Excluded in V1)"]
        Ext["Chrome MV3 Extension<br/>Causal Service Worker Storage & Site Adapters"]
        LiveSites["Live Job Sites & Personal Profile/DB"]
    end

    InBatch --> BranchA
    InCapture --> BranchB
    InFlow --> Flow
    Ext -.->|"HTTP Contract Boundary (Not Shipped in V1)"| BackendCore
    LiveSites -.->|"Blocked by sys.addaudithook"| BackendCore
```

更详细的双入口事务语义、单条 `SAVEPOINT` 时序与架构权衡（ADR）见 [docs/architecture.md](docs/architecture.md)。

---

## 核心数据闭环：一岗、两快照、三次输入

| 输入顺序 | 模拟动作（`POST /api/jobs/batch`） | 接口回执 | SQLite 实体与快照变化 |
| --- | --- | --- | --- |
| **第 1 次** | 首次提交合成岗位（`12-18K`） | `created=1, updated=0, unchanged=0` | 新建 1 条 `Job`（`id=1`）+ 第 1 条初始 `JobSnapshot` |
| **第 2 次** | 原样重复提交（或迟到旧观察 `capturedAt < last_seen_at`） | `created=0, updated=0, unchanged=1` | `capture_count` 递增，核心事实不回退，**不新增**冗余快照（仍为 1 条） |
| **第 3 次** | 实质薪资变更（`12-18K -> 16-24K`） | `created=0, updated=1, unchanged=0` | 原 `Job` 更新，追加第 2 条 diff `JobSnapshot`（含 `old_values`/`new_values`），同库 Dashboard 与 18 列 BOM CSV 回读一致 |

| 代表场景组 | 关键动作 | 实测结果摘要（完整 JSON 回执见 [docs/verification.md#scenario-receipts](docs/verification.md#scenario-receipts)） |
| --- | --- | --- |
| **场景 A：同库连续三步闭环** | 创建 → 原样重复 → 薪资变更 → Dashboard 与 CSV 同库核对 | `created=1 -> unchanged=1 -> updated=1`；`stable_job_id=1`，`snapshots=2`，18 列 BOM CSV（`efbbbf`）与 JSON 一致 |
| **场景 B：局部损坏与规则防损** | 3 项抓包第 2 项缺 `encryptJobId`；`score_job` 注入异常后更新/新建 | 第 2 项单条 `SAVEPOINT` 回滚保留 `[1, 3]` 与 `partial / rank_gaps`；规则异常后 2 岗入库且旧分清空为 `null` |
| **场景 C：Flow 防过期栅栏** | 冲突重放、pause→resume 后旧绑定/旧 attempt、capture 推进 | `F02` 返 `409 idempotency_mismatch`；`F03/F04/F05` 返 `409 stale ...`；`F07` 推进至 `jd waiting` |

---

<a id="quick-start"></a>
## 快速开始（Quick Start）

> 本仓库以**完整源码目录运行**，须保留 `backend/config/`、`backend/app/static/` 与 `docs/decisions.md`；不提供独立 wheel 构建或外部 `uvicorn` 监听服务启动方式，也不会自动加载 `.env`。首次安装依赖需联网，安装完成后全部测试与演示均在进程内离线运行。

### 1. 创建虚拟环境并安装依赖（Python `3.11+`，已验证 `3.13.7`）

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --no-cache-dir -r requirements-dev.txt
```

### 2. 运行静态检查与标准 `pytest` 监督套件

```bash
ruff check --no-cache .
ruff format --check --no-cache .
pytest -q
```

### 3. 运行离线业务演示与 Flow 状态机演示

```bash
python -I -B scripts/offline_demo.py        # 默认输出简洁摘要；完整明细写入 summary.json，或追加 --verbose
python -I -B scripts/offline_flow_demo.py
```

### 4. 清理临时运行产物

```bash
rm -rf .offline-runs
```

> 配置边界：[.env.example](.env.example) 仅包含安全边界注释，所有离线入口会在导入应用前主动清除继承的 `JOB_HUNTER_*`、`DATABASE_URL` 与代理环境变量。

---

## 核心工程亮点

1. **双分支事务边界、新鲜度保护与 `409` 身份冲突回滚**
   - `POST /api/jobs/batch` 按 `source_job_id -> canonical_url -> fingerprint` 收敛，同规范 URL 撞上不同稳定 ID 时立即 `session.rollback()` 整批回滚并返 `409 job_identity_conflict`；迟到旧观察（`capturedAt < last_seen_at`）不覆写当前实体事实，向前修正 `first_seen_at` 并计入 `unchanged`。
   - **代码与验证**：[models/job.py](backend/app/models/job.py) · [dedup.py](backend/app/services/dedup.py) · [job_service.py](backend/app/services/job_service.py) ｜ [worker_n1_cases.py](tests/worker_n1_cases.py)
2. **逐条 `SAVEPOINT` 局部隔离、统一重解析分类与 18 列安全 CSV**
   - `POST /api/captures` 与 `reparse_raw_responses` 共用 `_classify_apply_outcome`：每条记录独占 `session.begin_nested()`，一好一坏标 `partial` 并留存失败位置，全坏标 `failed`；`jobs_csv` 输出带 UTF-8 BOM 的 18 列 CSV，自动转义 `=`/`+`/`-`/`@` 公式前缀。
   - **代码与验证**：[capture_ingest.py](backend/app/services/capture_ingest.py) · [dashboard.py](backend/app/services/dashboard.py) ｜ [test_s2_synthetic.py](tests/test_s2_synthetic.py) · [worker_n1_cases.py](tests/worker_n1_cases.py)
3. **严格千分位薪资解析、可解释 TOML 规则引擎与异常清旧分**
   - `parse_salary` 使用合法 3 位千分位与整串 `fullmatch` 规范化月薪，拒绝无单位/非法分组/倒挂/模糊表达式（保留原文返 `None`）；`score_job` 产出字段与段落级 `MatchReason`，规则异常时主动清空全部匹配字段并记录 `match_score.failed`。
   - **代码与验证**：[salary.py](backend/app/services/salary.py) · [match_score.py](backend/app/services/match_score.py) · [match_rules.toml](backend/config/match_rules.toml) ｜ [test_s2_synthetic.py](tests/test_s2_synthetic.py) · [worker_n1_cases.py](tests/worker_n1_cases.py)
4. **Flow 幂等启动、`execution_epoch` / `attempt` 栅栏与 `ConfigBundle` fail-closed**
   - `start()` 绑定 `start_request_id` 与载荷哈希拒绝冲突重放（`409 idempotency_mismatch`）；`pause`/`resume` 递增 `execution_epoch` 拒绝过期绑定与过期 `attempt`；`/api/flows/current` 动态读取 `ConfigBundle` 首选启用城市；启动前 fail-closed 校验 8 份 TOML、10 个 `config-ref` 锚点及不可变 `guardrails.toml` 基线。
   - **代码与验证**：[search_execution.py](backend/app/services/search_execution.py) · [api/search_execution.py](backend/app/api/search_execution.py) · [config_bundle.py](backend/app/config_bundle.py) · [offline_safety.py](backend/app/offline_safety.py) ｜ [worker_flow_cases.py](tests/worker_flow_cases.py) · [test_s1_synthetic.py](tests/test_s1_synthetic.py)

---

## 范例配置与可自定义参数

本仓库仅内置通用软件工程合成示例（规则版本 `demo-s1-v1`、启用城市 `hangzhou`、虚构公司标记词），零个人求职偏好与真实企业名单。完整 10 文件配置约束见 [docs/contracts.md](docs/contracts.md)。

| 配置文件 | 可定制参数示例 | 仓库内置合成范例 | 校验约束说明 |
| --- | --- | --- | --- |
| [backend/config/profile.toml](backend/config/profile.toml) | `direction_order`、`directions.<id>.{p0,p1,p2,spare}` | 仅示例方向 `software`，词表为 `软件工程师`、`后端开发`、`数据库`、`技术文档` | 优先级词表须与 `unit_values.toml` 及 `run_plans.toml` 协同 |
| [backend/config/match_rules.toml](backend/config/match_rules.toml) | `profile.directions`、`profile.rules`、`scores`、`thresholds` | 通用 `software_demo` 规则链（H=100, M=70, boundary=50, L=20, excluded=0） | 禁止硬编码地点与公司标记（由统一作用域注入） |
| [backend/config/rules.toml](backend/config/rules.toml) | `[outsourcing]`、`[staffing_agency]`、`[priority]` | `示例外包甲公司`、`示例中介乙公司`、`示例待核实丙公司`、`DEMO_STAFFING` | 独立于 8 份 `ConfigBundle` 文件由 `job_rules.py` 加载 |
| [backend/config/sites.toml](backend/config/sites.toml) | `[sites.<source>.enabled]`、`[sites.<source>.cities.<city>]` | 仅 `boss` 与 `liepin` 启用 `hangzhou`；`job51`/`zhaopin` 关闭 | 启用城市须同时在 `protocols.toml` 与 `scope` 模板中定义 |

---

<a id="verification"></a>
## 验证范围与测试矩阵

> 以下三套验证入口按各自原生口径独立统计，不跨口径相加，也不将根目录与 `backend/` 两次 `pytest` 执行累加计数。

| 验证入口 | 原生通过统计 | 核心覆盖场景 | 测试实现文件 |
| --- | --- | --- | --- |
| `pytest -q`（根及 `backend/` 一致） | `33 passed`（`0 failed / 0 error / 0 skipped`） | 6 个监督核心场景 + 18 个隔离业务/回归用例（含新鲜度、千分位薪资、重解析失败留痕、动态默认城市）+ 9 个监督协议单测 | [test_offline_supervision.py](tests/test_offline_supervision.py)、[test_supervisor_protocol.py](tests/test_supervisor_protocol.py)、[worker_n1_cases.py](tests/worker_n1_cases.py) |
| `python -I -B scripts/offline_demo.py` | `15 PASS / 0 FAIL / 0 SKIP`（含 48 行筛选矩阵） | 边界/配置/零预设迁移（8 项）+ 三步变更快照、Dashboard/CSV 18 列同库核对、48 行筛选、规则异常防损、局部损坏与 CSV 转义（7 项） | [test_s1_synthetic.py](tests/test_s1_synthetic.py)、[test_s2_synthetic.py](tests/test_s2_synthetic.py) |
| `python -I -B scripts/offline_flow_demo.py` | `32 PASS / 0 FAIL / 0 ERROR / 0 SKIP` | Flow 幂等/过期 epoch/attempt/无证据拒绝与 capture 推进（8 项）+ 配置装配拒绝（21 项）+ 投影契约（1 项）+ 混合作用域查询（2 项） | [worker_flow_cases.py](tests/worker_flow_cases.py) |

- **已验证范围**：真实 FastAPI 路由、SQLAlchemy ORM、27 步零预设 SQLite 迁移、规则引擎、CSV 导出与 Flow 状态机在隔离临时 SQLite 库中的进程内执行；远端 GitHub Actions `Offline CI`（[ci.yml](.github/workflows/ci.yml)）与详细实测 JSON 回执见 [docs/verification.md](docs/verification.md)。
- **尚未覆盖边界**：真实浏览器渲染 [backend/app/static/dashboard.html](backend/app/static/dashboard.html)、私有 MV3 扩展与真实招聘站联调、外部 `uvicorn` 监听部署，以及 `starlette==1.6.0` + `httpx==0.28.1` 的 `StarletteDeprecationWarning`（已在 `docs/verification.md` 原样留证）。

---

## 项目结构与深度文档

```text
job-workbench/
├── .github/workflows/ci.yml        # GitHub Actions 离线 CI（ubuntu-latest, Python 3.13）
├── .env.example                    # 纯注释离线环境变量边界说明
├── .gitignore / .python-version / CHANGELOG.md / LICENSE / README.md
├── conftest.py / pytest.ini / requirements-dev.txt / ruff.toml
├── backend/
│   ├── pyproject.toml
│   ├── app/                        # FastAPI 路由、ORM、27 步迁移、核心服务与离线安全边界
│   └── config/                     # 9 份通用示例 TOML 配置 + README.md（10 个 config-ref 锚点）
├── docs/                           # architecture.md / contracts.md / decisions.md / verification.md
├── scripts/                        # 6 个隔离离线入口与监督辅助脚本
└── tests/                          # 2 个 pytest 监督测试 + 4 个隔离合成用例模块
```

| 文档 | 内容摘要 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 模块边界、双入口事务与单条 `SAVEPOINT` 时序图、4 项 ADR 与源码导航 |
| [docs/contracts.md](docs/contracts.md) | HTTP/409/422/新鲜度/CSV（含 100,000 条上限）契约、Flow 状态图与配置定制指南 |
| [docs/verification.md](docs/verification.md) | 离线/在线验证边界、复现命令、三套基线统计、完整实测 JSON 回执与已知警告留证 |
| [docs/decisions.md](docs/decisions.md) | `ConfigBundle` 安全基线校验所需的 `D-093` / `D-101` 决策摘要 |
| [backend/config/README.md](backend/config/README.md) | 10 份配置资源职责、`config-ref` 锚点及源码目录运行说明 |
| [CHANGELOG.md](CHANGELOG.md) | 公开能力与加固演进摘要 |

---

## 已知边界与许可说明

- `backend/pyproject.toml` 未打包静态资源与 `backend/config/`，当前仅支持完整源码目录运行；`GET /api/dashboard/jobs.csv` 采用同步内存构造并设单次 `100,000` 条上限（详见 [docs/contracts.md](docs/contracts.md)）。
- `sys.addaudithook` 旨在防范可信代码的误外呼与误写外部库，不替代操作系统级容器沙箱。
- **Engineering & AI Workflow Note**：本项目核心领域的三层数据模型、双分支事务与 `SAVEPOINT` 隔离策略、确定性规则边界、Flow 防过期栅栏以及自动化验收用例均由作者主导设计与裁定；开发过程中结合 AI 编码助手加速局部模块实现、重复性测试夹具编写与公开文档整理，所有合入公开仓库的代码均经过作者人工审查及本地测试闭环验证。
- **License**：本项目公开原创代码采用 [MIT License](LICENSE) 开源。
