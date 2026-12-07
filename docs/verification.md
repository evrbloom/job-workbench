# 验证边界、复现方法与测试基线（Verification Guide）

本文档说明 **Job Workbench** 公开展示版本的真实执行边界、独立复现命令、三套自动化验证套件的实测基线，以及已知依赖警告和未覆盖环境。

---

## 1. 验证边界声明（真实执行 vs. 离线隔离）

| 依赖 / 层级 | 当前验证模式 | 说明 |
| --- | --- | --- |
| **FastAPI 路由与业务服务** | 真实执行 | 所有 HTTP 接口、参数校验、去重、规则引擎、CSV 生成与 Flow 状态机均执行真实源码 |
| **SQLAlchemy + SQLite 数据库** | 真实临时库执行 | 每次运行与每个隔离 worker 自动创建全新临时 SQLite（启用外键与 WAL 模式），真实执行 27 步 `schema_migrations` 与事务提交/回滚 |
| **HTTP 传输层** | 进程内 ASGI `TestClient` | 通过 `fastapi.testclient.TestClient` 进程内调用应用，不启动外部 `uvicorn` 监听端口 |
| **外部网络、子进程与外部文件** | 进程级审计阻断 | 通过 `sys.addaudithook`（[offline_safety.py](../backend/app/offline_safety.py)）阻断真实 socket、DNS、UDP、监听、子进程启动及批准根目录之外的文件/SQLite 访问 |
| **Chrome MV3 扩展与真实招聘站** | 未纳入公开仓库 | 前端扩展源码、真实登录态会话、真实抓取数据库与录制均保留于私有工程环境，不在本仓库验证范围内 |

---

## 2. 环境准备与完整复现命令

```bash
# 1. 确认 Python 版本（要求 >=3.11；已验证 3.13.7）
python3 --version

# 2. 创建并激活独立虚拟环境，安装跨平台依赖（需联网；完成后可纯离线运行）
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --no-cache-dir -r requirements-dev.txt

# 3. 静态代码与格式检查
ruff check --no-cache .
ruff format --check --no-cache .

# 4. 标准 pytest 监督测试（仓库根目录与 backend/ 均可执行）
pytest -q

# 5. 离线业务闭环演示（boundaries + snapshot + rule_failure + partial_capture + CSV）
python -I -B scripts/offline_demo.py

# 6. 独立离线 Flow 与混合作用域回归演示
python -I -B scripts/offline_flow_demo.py
```

---

## 3. 合成样例与黄金场景索引

| 场景组 | 夹具 / 用例路径 | 核心验证目标 | 实测结果摘要 |
| --- | --- | --- | --- |
| **隔离边界与配置基线（8 项）** | [tests/test_s1_synthetic.py](../tests/test_s1_synthetic.py) | 环境清洗、`ConfigBundle` / `guardrails.toml` 拒绝、27 步零预设数据迁移与 017 通用回填、网络/文件/进程/DB 审计拦截 | `8 PASS / 0 FAIL / 0 SKIP` |
| **同库业务与异常防损（7 项 + 48 行矩阵）** | [tests/test_s2_synthetic.py](../tests/test_s2_synthetic.py) | 新建→重复→实质变更快照、18 列 BOM CSV 同库核对、48 组正反筛选矩阵、规则异常清空旧分、单条 `SAVEPOINT` 局部损坏隔离、CSV 公式前缀转义 | `7 PASS / 0 FAIL / 0 SKIP`（合计 `offline_demo.py` 为 `15 PASS`） |
| **身份冲突回滚、重解析与加固回归（18 项）** | [tests/worker_n1_cases.py](../tests/worker_n1_cases.py) | 稳定 ID / URL / 指纹去重、`409 job_identity_conflict` 整批回滚、重解析与 422/404 契约、迟到旧观察新鲜度保护、严格千分位薪资解析、重解析写入失败分类留痕与动态默认城市 | `18 PASS`（经 `pytest` 监督） |
| **监督协议校验单测（9 项）** | [tests/test_supervisor_protocol.py](../tests/test_supervisor_protocol.py) | 验证 `pytest_supervisor.validate_result` 对假阳性退出码、计数不一致、跳过的严格拦截 | `9 passed`（主进程零 `app` 导入） |
| **Flow 防过期与混合作用域（32 项）** | [tests/worker_flow_cases.py](../tests/worker_flow_cases.py) | Flow 幂等与冲突（`F01–F02`）、pause/resume 递增 epoch 拒绝旧绑定/旧 attempt（`F03–F05`）、无证据拒绝（`F06`）、capture 推进至 `jd waiting`（`F07`）、默认关闭拒绝（`F08`）、配置装配拒绝（`A01–A21`）、投影与混合作用域只读查询（`P01`, `S01–S02`） | `32 PASS / 0 FAIL / 0 ERROR / 0 SKIP` |

---

## 4. 静态检查与测试基线结果

> 所有统计严格采用各工具原生口径独立汇报（不把 `pytest`、`offline_demo.py` 与 `offline_flow_demo.py` 的计数混加，也不把根与 `backend/` 两次 `pytest` 执行累加）。

| 检查项 / 测试范围 | 执行命令 | 运行环境 | 实测日期 | 退出码 | 原生统计结果 |
| --- | --- | --- | --- | ---: | --- |
| Ruff Lint | `ruff check --no-cache .` | `ruff 0.16.4` / Python `3.13.7` (macOS arm64) | 2026-12-07 | `0` | `All checks passed!` |
| Ruff Format | `ruff format --check --no-cache .` | `ruff 0.16.4` / Python `3.13.7` (macOS arm64) | 2026-12-07 | `0` | 全部 Python 文件格式一致 |
| 根 `pytest` 套件 | `pytest -q` | `pytest 8.4.2` / Python `3.13.7` | 2026-12-07 | `0` | `33 passed`（0 failed / 0 error / 0 skipped） |
| `backend/` `pytest` 套件 | `cd backend && pytest -q` | `pytest 8.4.2` / Python `3.13.7` | 2026-12-07 | `0` | `33 passed`（与根目录收集完全一致） |
| 离线业务演示 | `python -I -B scripts/offline_demo.py` | Python `3.13.7` + 隔离 SQLite | 2026-12-07 | `0` | `15 PASS / 0 FAIL / 0 SKIP` |
| 独立 Flow 演示 | `python -I -B scripts/offline_flow_demo.py` | Python `3.13.7` + 隔离 SQLite | 2026-12-07 | `0` | `32 PASS / 0 FAIL / 0 ERROR / 0 SKIP` |
| 远端 `Offline CI` | [ci.yml](../.github/workflows/ci.yml) 全量步骤 | `ubuntu-latest` / Python `3.13` | 2026-12-04 | `0` | 远端 GitHub Actions `Offline CI`（`ci.yml`，`ubuntu-latest` / Python 3.13）已实跑通过（见 https://github.com/evrbloom/job-workbench/actions/workflows/ci.yml ；本批提交推送后将自动触发最新 CI 运行） |

### 已知依赖警告原文留证

在当前依赖组合（`fastapi==0.141.1`、`starlette==1.6.0`、`httpx==0.28.1`）下，启动 `TestClient` 的隔离子进程 `stderr` 中均原样输出以下弃用警告；本仓库选择诚实留证，不全局屏蔽，也不在无完整回归的情况下盲目切换 `httpx2`：

```text
.../site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
  from starlette.testclient import TestClient as TestClient  # noqa
```

---

## 5. 尚未覆盖环境与已知边界

以下场景受限于离线展示边界或未纳入本仓库范围，**不以当前自动化绿灯代为背书**：

1. **浏览器前端渲染**：[backend/app/static/dashboard.html](../backend/app/static/dashboard.html) 仅确认随静态路由打包存在，未在真实浏览器中执行 DOM/交互验证。
2. **Chrome MV3 扩展与真实招聘站联调**：真实页面采集、扩展侧 Service Worker 唤醒恢复与站点风控联调属于私有工程范围。
3. **外部网络服务与多进程并发**：本仓库不提供外部 `uvicorn` 监听启动入口，未对多线程/多进程高并发 SQLite 锁竞争进行压测。
4. **独立 wheel 构建安装**：`backend/pyproject.toml` 未声明静态资源与配置目录的打包规则，请始终基于完整源码目录运行。

---

<a id="scenario-receipts"></a>
## 6. 代表场景完整实测 JSON 回执

> 以下 JSON 均来自本仓库离线合成数据与真实临时 SQLite 的实测输出（原位于首页 `README.md`，现迁至此处以保持首页首屏简洁）。

### 6.1 场景 A：三步更新快照、规则解释与同库 CSV 回读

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

### 6.2 场景 B：3 项局部损坏隔离与规则异常防损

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

### 6.3 场景 C：Flow 防过期栅栏与 Capture 推进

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
