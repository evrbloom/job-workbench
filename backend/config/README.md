# 离线示例配置

`ConfigBundle` 严格加载八份核心 TOML；`rules.toml` 仍由 `job_rules` 单独读取。
画像、匹配规则、公司标记、城市及深度均为通用合成示例，不代表个人求职偏好。
`protocols.toml` 保留协议字段以供离线解析与边界校验；公开仓库不包含采集客户端或浏览器扩展。
示例只启用已保留杭州编码的 `boss`/`liepin`；`job51` 不扩写未经核实的城市编码，解析器仍保留。
`policy_templates` 全部关闭 `automation_enabled`，限额较安全边界基线更保守。
`guardrails.toml` 保留基线、放宽引用与完整摘要校验；不代表本项目授权在线动作。

- 站点 <!-- config-ref: sites.toml#sites.boss.policies -->
- 协议 <!-- config-ref: protocols.toml#protocols.boss.city_codes -->
- 范围 <!-- config-ref: policy_templates.toml#templates.scope.demo -->
- 节奏 <!-- config-ref: policy_templates.toml#templates.pace.boss -->
- 详情 <!-- config-ref: policy_templates.toml#templates.jd.boss -->
- 画像 <!-- config-ref: profile.toml#directions -->
- 范围预设 <!-- config-ref: run_plans.toml#presets -->
- 深度 <!-- config-ref: unit_values.toml#sources.boss.defaults -->
- 匹配 <!-- config-ref: match_rules.toml#profile -->
- 安全边界 <!-- config-ref: guardrails.toml#guardrails -->

未知键、坏引用、越过有效边界和 baseline 变更均会被启动前校验拒绝（对应边界反例见 `tests/test_s1_synthetic.py`）。
修改示例配置后请使用项目离线入口重新验证，不得关闭校验或篡改已批准摘要。

## 源码目录运行与环境说明

本项目采用**完整源码目录运行**（不作独立 wheel 构建或 editable 安装）。
运行与测试依赖见根目录 `requirements-dev.txt`（声明 FastAPI、Pydantic、SQLAlchemy、Uvicorn、HTTPX、pytest、Ruff 等直接依赖）；保留 `uvicorn[standard]` 仅满足应用依赖声明，不提供外部监听服务启动入口。

| 设置/资源 | 谁提供 | 缺失或外部传入时的行为 |
| --- | --- | --- |
| `.env` / 密钥 | 演示不需要 | 不自动读取 `.env`；没有必填密钥，不应填写真实凭据 |
| `JOB_HUNTER_DB_PATH` | 安全入口 | 净化继承值，指向本次全新合成库；不得切换真实库 |
| `JOB_HUNTER_LOG_FILE` / `JOB_HUNTER_LOG_LEVEL` | 安全入口 | 净化继承值，设置本次输出目录和 WARNING |
| `JOB_HUNTER_DEV_RECORD` / `JOB_HUNTER_CAPTURE_DIR` | 安全入口 | 固定禁用录制，捕获路径为本次禁用目录 |
| `DATABASE_URL`、代理、继承 Python 路径 | 不作为演示配置 | 入口净化；解释器同时使用 `-I` |
| 数据库、日志、临时输出 | 项目 `.offline-runs/` 下本次私有目录 | 入口新建；不回退任何外部数据库/录制，不开放任意输出根 |
| 八份 ConfigBundle TOML + `rules.toml` | 本目录 | 缺失、未知键或坏引用按 fail-closed 校验拒绝；不能删除校验换取通过 |
| 配置 README / 根 `docs/decisions.md` | 完整源码目录 | 是配置校验的真实依赖；不能只复制 `app` 目录运行 |
| `backend/app/static/dashboard.html` | 完整源码目录 | 静态资源随后端提供，浏览器端 UI 渲染不在离线范围内验证 |

根 `.env.example` 仅含注释，用于说明上述边界；复制为 `.env` 不会改变运行行为。
依赖安装与业务运行分离：安装阶段使用 `pip install -r requirements-dev.txt`；业务运行继续沿用进程内 `sys.addaudithook` 离线边界。
