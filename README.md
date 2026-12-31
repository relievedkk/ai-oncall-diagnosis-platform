# AI OnCall

智能运维诊断平台

面向研发与运维团队的故障诊断系统，将 **告警、指标、日志与知识库** 串联到同一条可追踪的排障流程中，支持从告警触发、异步诊断到报告留存与受控处置提案。

项目围绕长任务可靠执行、证据可信性、模型权限与部署恢复设计：诊断在独立 Worker 中运行，状态与检查点持久化，浏览器断线后可继续查看同一任务。

**技术栈：** Python 3.11–3.13 · FastAPI · LangGraph · PostgreSQL · RabbitMQ / Celery · Milvus · MCP · Prometheus / Alertmanager

[快速开始](#快速开始) · [工程设计](#关键工程设计) · [验证记录](#质量与验证) · [运行手册](docs/windows-operations.md) · [接口与安全](docs/api-and-security.md)

## 业务试点

在“服务监控”选择一条业务链，核对当前采样、上下游和未恢复告警。打开任务后查看证据、认领和交接。任务结束后发布复盘，在“质量与成本”回查未命中样本和改进项。

| 入口 | 可以完成的工作 |
| --- | --- |
| [业务接入](docs/business-sources.md) | 登记独立 Alertmanager 来源，分离预生产与生产，预览服务路由，检查投递状态与配置缺口 |
| [容量压测](docs/capacity.md) | 通过命令行执行隔离写入或授权预生产只读测试，在浏览器本地对照分档报告 |
| [故障评测](docs/field-cases.md) | 值班员交叉复核已发布复盘，管理员冻结批次、分离题目与答案、对比候选和历史诊断 |
| [告警聚合](docs/reliability.md#告警聚合) | 对照接入次数、告警周期和事件组，核实依赖服务的先后顺序，按规则临时静默 |
| [可靠性与追踪](docs/reliability.md) | 查看服务目标、错误预算、失败样本和任务链路，区分诊断耗时与业务可用性 |
| [处置中心](docs/controlled-remediation.md) | 复核证据与审批，查看执行、验证、回滚及熔断状态 |
| [服务监控](docs/observability.md) | 接入业务服务、校验目录、查询 Prometheus、展开依赖关系、核对采样及告警 |
| [故障复盘](docs/incident-reviews.md) | 按实际根因修订复盘，记录负责人和期限，回放证据时间线，导出已发布记录 |
| [质量与成本](docs/incident-reviews.md#统计口径) | 观察复盘覆盖、根因命中、错误确诊、队列时延和有用量依据的模型估价 |
| [知识管理](docs/knowledge-center.md) | 搜索、预览、上传、核对索引版本，受控重建指定文档 |
| [组织与权限](docs/organization.md) | 配置团队服务范围、可选 OIDC 登录与应急本地账号 |

[第五阶段大纲与验收](docs/phase-five.md) · [容器联调与跨节点验证](docs/fleet.md) · [34 起公开事故实测](docs/public-incidents.md) · [真实监控、日志、云事件和电商 HTTP 回放](docs/public-signals.md)

管理员可在「故障评测 → 数据回放」查看 17 条监控序列、2,000 条日志、8 起服务事件和 178,939 次电商 HTTP 请求。浏览器支持定位流量高峰、试算连接中断对统计口径的影响和本机报告比对。所有公开样本均排除在生产验收之外。

安装项目依赖后，从项目根运行 `python -m app.evaluation.public_http` 即可完全离线验证电商状态码统计。[数据来自 Grzegorz Chodak](https://zenodo.org/records/18895701)，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 标注来源并只保留分钟计数。下列命令用于另外三类公开数据。首次下载前请阅读[来源与用途限制](docs/public-signals.md#来源与用途限制)，尤其是 Loghub 的研究和学术用途条款。

```powershell
python -m app.evaluation.public_signals fetch --frozen-history
python -m app.evaluation.public_signals run --frozen-history --verify static/public-signals-v1.json
```

管理员在“业务接入”可按服务检查同一周期从消息发布、诊断到恢复和复盘的记录。在“容量压测”选择本机、隔离容器或授权预生产的 JSON 文件，可分阶段核对每个实例的吞吐、延迟和错误。在“故障评测 → 公开事故”可比较检索和本地模型，查看运营方复盘。企业验收只使用有生产来源、经独立复核的自有事故。

[第四阶段大纲与验收](docs/phase-four.md) · [来源配置示例](config/business_sources.example.json) · [离线评分协议](docs/field-scoring.md)

[第三阶段大纲与验收](docs/phase-three.md) · [生产诊断](docs/production-diagnosis.md) · [多实例部署](docs/high-availability.md)

[第二阶段大纲](docs/phase-two.md) · [容量和故障演练](docs/pilot-drills.md) · [合成回放与对照](docs/replay-and-comparison.md)

默认目录仅登记平台自身。请按[示例](config/service_catalog.example.json)接入经过授权的业务数据。企业登录和团队隔离默认关闭。团队模式下服务受限的账号只能访问授权范围内的监控、自动任务、交接及复盘，部署级管理员和受信机器凭据保留全局范围。

## 值班工作台与团队交接

登录后默认打开值班工作台。有全局访问范围的账号可切换到运维助手，原有对话、上传、主动巡检与手动告警诊断入口保留。

1. **筛选任务**。默认展示近 7 天的可见任务。按服务、告警或任务编号搜索，结合级别、来源和跟进状态筛选。点击概览中的执行异常可查看失败、中断和死信任务。列表每 30 秒自动更新，支持关闭自动刷新。
2. **核查证据**。点击任务查看摘要、完整报告和执行步骤。点击可定位的证据引用展开对应记录。选择“向助手追问”会生成一段可修改的草稿，确认发送后才调用模型。
3. **认领和交接**。在“值班交接”中认领任务、记录排查进展，换班时释放给下一个值班员。并发编辑冲突会提示刷新并保留当前页面内的备注草稿。人工复核不会自动关闭告警，也不会执行处置。
4. **跟踪恢复**。Publisher 定期回收执行租约已过期的任务。执行失败时，重试或死信事件与任务状态在同一事务中保存。通过 `oncall_diagnosis_expired_leases` 观察超时积压。

**已有部署升级**请先阅读[部署顺序](docs/diagnosis-recovery.md#部署顺序)。用 `python -m app.services.catalog_schema config/service_catalog.json` 预检实际服务目录。备份并暂停任务接入，核对处置队列和未完成动作后停止旧版 Publisher，排空并停止诊断及处置 Worker。在目标数据库执行 `uv run alembic upgrade head`，确认迁移到 `20261230_0017`。使用同一版本发布 API、Worker 和 Publisher，恢复前检查消费者、工作台、交接和复盘。回退 0017 会清除[先于触发到达的恢复记录](docs/reliability.md#乱序通知)。回退 0016 会丢失业务来源、证据轮次、按来源设置的静默及评测记录。回退 0015 会丢失静默历史、重复通知统计和执行轨迹。回退 0014 会删除复盘表和诊断用量计数，再回退 0013 会删除交接表。降级前请单独导出需保留的记录。

[企业化改造大纲](docs/enterprise-roadmap.md) · [界面设计与验收](docs/interface-design.md) · [工作台查询](docs/diagnosis-workspace.md) · [值班员账号](docs/operators.md) · [值班交接](docs/handoff.md) · [恢复与告警](docs/diagnosis-recovery.md)

## 无凭据重放与方案对照

想先检查项目行为，可在安装依赖后启动独立演示，无需模型密钥、云日志凭据或 Docker：

```powershell
uv sync --frozen
uv run python -m app.demo --port 9911
```

打开 [本机重放演示](http://127.0.0.1:9911)，选择 12 个合成案例之一，查看 Agent 或固定“指标 → 日志 → 总结”流程的工具轨迹、证据引用和诊断边界。终端按 `Ctrl+C` 退出。

```powershell
uv run python -m app.evaluation.compare_cli --mode replay --output-dir .runtime/comparison
```

默认重放使用脚本化模型响应，只验证流程、结果契约与引用校验，**不是根因准确率测试，也不证明 Agent 优于固定流程**。案例期望独立保存，人工复核未完成时评分为空；真实模型实验需要显式选择 `live --allow-live`，会消耗配置供应商的模型额度，本次交付不自动运行。安装、案例口径、对照参数和输出解释见 [重放与对照说明](docs/replay-and-comparison.md)。

诊断报告同时保留 Markdown 和结构化 `diagnosis_result`，区分待复核的诊断结论、证据不足、预算耗尽、依赖失败、无活跃告警及旧报告未校验。任务执行结束不代表根因已经确认。升级已有数据库前执行 `uv run alembic upgrade head`；本次新增的结果字段允许旧报告为空。

> 当前交付包含 Windows 单机托管、隔离恢复演练和 Kubernetes 多实例模板。诊断可查询 Prometheus 与腾讯云 CLS。处置默认 **Dry Run**，真实通道仅允许在指定无状态服务审批后扩容一个副本，并在满足条件时撤回该次扩容。

## 解决什么问题

故障排查通常需要在监控、日志和文档之间切换；一次模型回答也难以覆盖任务中断、重复告警、证据缺失与操作授权等问题。本项目将排障过程组织为可恢复的后台任务，并把需要确定性保证的控制逻辑放在模型之外。

- **统一排障入口**：自然语言对话、手动诊断与 Alertmanager 自动诊断；通过 MCP 查询指标与日志，支持 Markdown、TXT、PDF、DOCX 知识文档的分块、向量化与 RAG 检索。
- **持续诊断流程**：Planner 制定计划，Executor 查询证据，Replanner 根据结果调整步骤，最终保存报告、步骤和证据。
- **持久任务与实时进度**：高低优先级队列隔离，支持重试、死信重放、SSE 游标重连与页面刷新恢复。
- **受控处置提案**：模型只提交结构化意图，策略校验、审批、执行与验证由确定性状态机控制。
- **可维护的本机部署**：进程守护、独立探针、积压告警、共享模型额度、冷备恢复演练及应用版本回滚。

## 系统架构

Windows 托管模式下，API 与 MCP 运行在宿主机，数据服务、任务 Worker 和监控组件运行在 Docker 中。

```mermaid
flowchart TB
    User["Web / OnCall 工程师"] --> API["FastAPI"]
    AM["Prometheus / Alertmanager"]
    AM -->|Webhook| API
    API -->|任务与 Outbox 同事务写入| PG[("PostgreSQL")]
    PG --> Pub["Outbox Publisher"]
    Pub --> Workers["RabbitMQ / Critical · Default Worker"]
    Workers --> Agent["LangGraph 诊断工作流"]
    Agent --> MCP["MCP · 指标与日志"]
    Agent --> RAG["RAG / Milvus · 运维知识"]
    Agent -->|步骤 / 证据 / 报告 / 检查点| PG
    API -->|读取持久事件 / SSE| User
    Agent -->|ActionIntent| Policy["Policy / 审批 / 审计"]
    Policy --> PG
    Policy -->|授权动作经独立队列投递| DryRun["Remediation Worker · 默认演练"]
```

**一次自动诊断：** Prometheus 告警经 Alertmanager 进入 API，任务与 Outbox 先落库；Publisher 投递消息后，Worker 领取执行租约并运行诊断。过程事件持续写入 PostgreSQL，前端按游标订阅。暂时失败进入重试，耗尽重试进入死信；处置提案独立经过证据与授权检查。

## 关键工程设计

| 工程问题 | 实现与取舍 | 代码入口 |
| --- | --- | --- |
| 数据库写入成功，但消息未投递 | Transactional Outbox 将任务与待发布事件原子写入；发布失败退避重试，消费者按持久状态幂等处理。采用至少一次投递语义 | [任务仓储](app/repositories/diagnosis.py)、[Publisher](app/workers/outbox_publisher.py) |
| Worker 重启或租约过期后，旧执行者继续写入 | 每次领取生成独立 `execution_token`；步骤、报告与检查点写入验证当前所有权，诊断检查点在同一数据库事务内加锁 | [执行器](app/services/diagnosis_runner.py)、[检查点栅栏](app/core/checkpoint_fencing.py) |
| 检索到旧版本文档，或并发替换破坏索引 | PostgreSQL 协调跨进程读写，版本记录限定可检索内容；先写入并 flush 新版本，再删除旧向量。跨库一致性通过协调协议维护 | [向量管理](app/services/vector_store_manager.py) |
| 模型建议越权，或把缺失证据当作结论 | 服务目录约束工具范围；敏感数据脱敏并限制大小；处置检查服务归属、实例、时效和证据来源，Policy 默认拒绝不满足条件的动作 | [证据校验](app/core/remediation_evidence.py)、[Policy](app/harness/policy.py) |
| 多进程争用模型额度，重试绕过预算 | PostgreSQL 共享并发租约、分钟调用次数与输入字节配额；单次诊断另有持久预算，重试不重置。当前不提供精确 Token 或金额计费 | [共享额度](app/services/shared_model_quota.py)、[数据边界](app/core/data_safety.py) |
| 浏览器断线后重复创建任务或丢失进度 | `Idempotency-Key` 创建任务，`Last-Event-ID / after_id` 恢复订阅；前端事件去重、终态防回退、账号切换清理状态 | [任务 API](app/api/aiops.py)、[前端重连](static/diagnosis-stream.js) |
| 停机、备份与发布时仍有任务写入 | 维护准入与排空后再停写；冷备恢复使用新建隔离资源；应用发布绑定不可变代码包和 Worker 镜像，回滚前检查 schema 兼容性 | [运行保障](oncall_ops/)、[操作手册](docs/windows-operations.md) |

处置控制链为 `意图 → 证据冻结 → Policy → 按模式审批 → 执行 → 验证 → 必要时最多一次回滚`。Agent 不持有基础设施写凭证，机器 API Key 不能批准处置。真实执行需要显式启用受控 HTTPS 适配器、审批模式、服务白名单与独立凭据，接入方式见[受控扩容手册](docs/controlled-remediation.md)。

## 快速开始

**前置条件：** Python 3.11–3.13、uv、已运行的 Docker Desktop，以及有效的 DashScope API Key。接入官方腾讯云 CLS 还需要 Node.js/npm 与日志查询凭证；未配置云凭证时使用本地示例日志。

在 Windows PowerShell 中执行：

```powershell
git clone https://github.com/relievedkk/ai-oncall-diagnosis-platform.git
cd ai-oncall-diagnosis-platform

uv sync --frozen
Copy-Item .env.example .env
notepad .env
# 填写 DASHSCOPE_API_KEY 后，生成独立的本地认证凭据：
uv run python app/local_env.py --env-file .env --provision-infrastructure

.\scripts\oncall-windows.ps1 start
.\scripts\oncall-windows.ps1 status
```

登录 [http://localhost:9900](http://localhost:9900)，使用 `.env` 中的 `ADMIN_USERNAME` 与首次生成的 `ADMIN_PASSWORD`。凭据生成命令不会输出密钥内容；首次配置时才复制模板，已有 `.env` 不要覆盖。

旧版本地环境若仍使用 PostgreSQL、RabbitMQ 或 MinIO 默认凭据，不要直接改 `.env`，也不要启动托管服务。先冷备数据卷，再按对应服务的恢复流程离线迁移凭据；当前版本会拒绝弱凭据启动，且不提供无法保证掉电恢复的在线轮换命令。

新建环境使用模板中的 `ONCALL_MINIO_IMAGE` 固定镜像摘要。已有配置缺少该字段时，Compose 保留原服务版本以避免直接更改数据卷。若旧镜像拉取失败，先确认是否存在旧卷，再按[存储镜像与恢复验证](docs/development.md#存储镜像与恢复验证)处理。启用 CLS 日志落盘后，Windows 快速启动和托管启动都会验证本机与 Worker 的日志目录可双向读写。

托管入口会启动数据服务、执行首次迁移、启动 Worker/Publisher、监控栈和原生 API/MCP，并检查就绪状态。运行后可上传 `aiops-docs/` 中的示例文档；为业务服务配置指标与日志映射时，编辑 [服务目录](config/service_catalog.json)。

| 入口 | 地址 / 命令 |
| --- | --- |
| Web / 登录 | [localhost:9900](http://localhost:9900) / [/login](http://localhost:9900/login) |
| 存活 / 就绪 | `/live` 公开；`/ready` 需要认证 |
| Prometheus / Alertmanager | [localhost:9090](http://localhost:9090) / [localhost:9093](http://localhost:9093) |
| RabbitMQ / Milvus 管理 | [localhost:15672](http://localhost:15672) / [localhost:8001](http://localhost:8001) |
| 独立探测 | `.\scripts\oncall-windows.ps1 probe -Once` |
| 停止托管 API/MCP | `.\scripts\oncall-windows.ps1 stop`；Docker 数据服务与 Worker 保留运行 |

Linux/macOS 开发启动、单组件排查及测试环境准备见 [开发指南](docs/development.md)；备份、隔离恢复、发布回滚和登录启动任务见 [Windows 运行手册](docs/windows-operations.md)。完整配置以 [.env.example](.env.example) 为准，API 文档默认关闭。

## 质量与验证

**当前发布基线**。在短路径测试目录下，最近一次全量 Python 回归为 2277 passed、2 failed、83 skipped，Node 回归 83 passed。仅剩两项 Windows ACL 检查受当前受限沙箱权限影响，数据库、Docker 和真实外部依赖用例仍按门控跳过。当前环境未运行完整依赖栈时，迁移当前状态和真实链路不能视为已验收。发布前请以 [生产就绪清单](docs/production-readiness.md) 和 `python scripts/release_preflight.py --strict --live` 的结果为准。

**2026-12-29 第三阶段本地验收**。PostgreSQL 16 隔离库全量回归通过 1551 项，跳过 11 项。收紧处置证据绑定后，相关回归 611 项通过，与全量用例存在重叠。Node 测试通过 47 项。Chrome 验证了临时静默、解除静默、服务目标、执行链路、演练审批与团队隔离。合成回放仍为 113/120 条规则满足。详见[验收边界与复验顺序](docs/phase-three.md)。

**2026-12-29 第二阶段本地验收**。在 Windows、Python 3.13、PostgreSQL 16 隔离库中，1446 项 Python 测试通过、11 项跳过。45 项 Node 测试通过。Chrome 通过本地 ASGI 测试通道使用实际账号会话及模拟 Prometheus 采样。已验证团队筛选、版本冲突、复盘回放、导出和质量回查。企业身份源、付费模型、Milvus 与真实队列的联调仍需在预生产环境完成。12 组合成双策略回放的 120 条规则满足 113 条，未满足项涉及无告警、缺失日志和反证覆盖。规则统计不衡量真实根因准确率。

**2026-12-29 值班工作台本地验收**。Windows、Python 3.13 和隔离的 PostgreSQL 16 环境中，Python 回归 1395 项通过、11 项跳过。跳过项涉及平台权限、可选外部依赖与实验归档。Node 前端回归 37 项全部通过。使用合成任务在 Chrome 中验证了双账号交接冲突、证据定位、追问草稿和移动端布局，完成迁移升级、回退和再升级。未在本轮重跑 Docker 故障演练、真实消息队列与模型联调。

以下保留 **2026-10-25 历史验收快照**。GitHub Actions 的最新执行结果见 [CI](https://github.com/relievedkk/ai-oncall-diagnosis-platform/actions)。

| 验证项 | 结果与范围 |
| --- | --- |
| Python 自动化回归 | **858 passed / 4 skipped**；Windows、Python 3.13、完成 Alembic 迁移的独立 PostgreSQL 测试库；4 项为显式外部集成门控 |
| 前端回归 | **28 passed**；覆盖 SSE 分帧、断线恢复、幂等创建、刷新恢复、终态与账号隔离 |
| Docker 隔离冷备恢复 | 合成 PostgreSQL / RabbitMQ / Milvus 数据及上传文件内容比对通过，详见 [验收记录](docs/windows-operations-verification.md) |
| Windows 托管与镜像 | API / 两个 MCP 就绪、原生服务无即时重启、业务队列消费者及 Worker 镜像内服务目录检查通过 |
| 持续集成 | 配置 Ruff、Bandit、依赖审计、迁移检查、PostgreSQL 回归与 Compose 校验；具体状态以 CI 为准 |

```bash
uv sync --frozen --extra dev
uv run pytest -q
node --test tests/*.test.cjs
```

PostgreSQL 集成测试需要先在独立测试库执行迁移并设置 `TEST_DATABASE_URL`，Docker/本地依赖测试需要显式开启门控，步骤见 [测试说明](docs/development.md#测试与质量检查)。

诊断质量另外使用固定案例进行**关键词与证据存在性门禁**，检查根因词组、证据类型、报告结构与禁用结论；不将其解释为真实故障根因准确率。用户反馈、样本数与覆盖率单独统计，评测流量不计入真实使用数据，口径见 [使用反馈](docs/usage-feedback.md)。

## 项目导航

```text
app/
├── agent/aiops/       # Plan-Execute-Replan 诊断工作流
├── api/               # 对话、任务、告警、处置与认证
├── harness/           # 结构化意图、Policy 与受控 Gateway
├── repositories/      # 诊断、处置与配额持久化
├── services/          # RAG、编排、模型额度与服务目录
├── tasks/             # Celery 诊断 / 处置任务
└── core/              # 认证、证据、检查点与模型数据边界
oncall_ops/            # 守护、探针、冷备恢复、发布回滚
mcp_servers/           # Prometheus 与 CLS 工具服务
migrations/           # Alembic 数据库迁移
monitoring/           # 指标采集与告警规则
static/               # Web 界面及 SSE 重连
tests/                # Python 与 Node 回归
```

| 深入阅读 | 内容 |
| --- | --- |
| [开发指南](docs/development.md) | 跨平台启动、依赖与端口、测试、故障注入、常见排查 |
| [接口与安全约束](docs/api-and-security.md) | API 索引、认证、任务重连、处置授权与数据边界 |
| [Windows 运行手册](docs/windows-operations.md) | 部署、探测、备份恢复、共享额度、发布回滚 |
| [运行保障验收](docs/windows-operations-verification.md) | 已验证能力、演练内容与上线前待验收项 |
| [MCP 接入说明](mcp_servers/README.md) | 新服务映射、官方 CLS 网关、持续日志上传 |
| [使用反馈与统计口径](docs/usage-feedback.md) | 反馈解决率、覆盖率、耗时与模型用量 |

## 交付范围与后续工作

第四阶段已提供业务来源接收器、容量压测工具和经独立复核的故障评测流程。业务入口默认关闭，先配置服务目录和 `BUSINESS_SOURCES_PATH`，使用独立令牌在预生产完成影子校验。当前验证使用隔离数据库、合成样本和浏览器。生产容量、业务效果、跨主机容灾和外部控制端仍需在获授权的环境实测。

- **生产接入**需验证 HTTPS 控制端的最小权限、幂等以及回滚。验收前保持 Dry Run。
- **运行环境**：接入异机故障通知、异地加密备份与高可用组件；在脱敏业务数据副本上验证恢复与 schema 兼容。
- **容量与质量**：按实际工作负载压测、制定 SLO，积累人工标注的真实故障样本。当前没有宣称生产使用规模、MTTR 改善或根因准确率。

本地 Compose 使用首次配置时生成的独立随机凭据，端口仅发布到回环地址；API 为便于容器抓取指标监听宿主机接口。外部部署仍需配置网络隔离、TLS、组织级密钥托管与轮换、访问控制，具体检查项见运行手册。

## 许可证

[MIT License](LICENSE)
