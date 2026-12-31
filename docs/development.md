# 开发、测试与故障排查

[返回项目首页](../README.md) · [接口与安全](api-and-security.md) · [Windows 运行手册](windows-operations.md)

本文保存开发环境的操作细节。Windows 托管部署、独立探测、维护窗口、备份恢复和发布回滚以运行手册为准。

## 启动方式

升级诊断 Worker 与 Publisher 时，请先核对[诊断恢复与部署顺序](diagnosis-recovery.md#部署顺序)，避免旧进程消费新格式的重试和死信消息。

需要 Python 3.11–3.13、Docker、uv 和 DashScope API Key。官方腾讯云 CLS 接入另需 Node.js/npm 和云凭证；默认本地 CLS 仅提供示例日志。

知识库仍使用 PyMilvus 的 Collection 接口，驱动已声明将在 3.1 移除这类接口。锁文件使用 3.0.2，依赖上限设为 `<3.1`。升级前应先改用 MilvusClient，再在隔离集合验证建表、索引、加载、检索和清理。不要直接在业务向量库试升。

pytest 缓存位于 `.runtime/pytest-cache`。开发验证可先执行 `python -m app.evaluation.public_http`，无需模型密钥、研究日志或业务数据。发布前可按[五组件隔离联调步骤](public-signals.md#在本机复验登录和队列状态)检查实际 HTTP 登录、告警报告和 Worker 上下线。

### Windows 托管运行

首次配置、凭据生成和启动命令见 [README](../README.md#快速开始)。托管入口会启用跨进程共享模型额度；状态和日志位于 `.runtime/operations/`。

```powershell
.\scripts\oncall-windows.ps1 status
.\scripts\oncall-windows.ps1 probe -Once
.\scripts\oncall-windows.ps1 stop
```

`stop` 停止托管的 API/MCP，保留 Docker 数据服务与 Worker。Docker 栈的维护停写由备份与发布流程协调，详见运行手册。

### Windows 开发运行

首次复制 `.env.example` 为 `.env`，填写 `DASHSCOPE_API_KEY` 后执行：

```powershell
.\start-windows.bat
.\stop-windows.bat
```

开发脚本同步依赖、生成缺失的本地认证凭据、启动数据服务和监控栈、迁移数据库、启动 Worker/MCP/API，并上传示例知识文档。开发停止脚本保留 Docker 数据卷。批处理的 `--managed` 参数可转入托管模式；托管模式须先按 README 完成环境准备。

本机浏览器联调建议显式设置 `ONCALL_LOCAL_LOOPBACK_ONLY=true`、
`MCP_CLS_MODE=mock` 和 `ALLOW_MOCK_CLS=true`。这样 API 只监听回环地址，浏览器可继续使用普通 HTTP 会话，Worker 仍可通过 `host.docker.internal` 访问 MCP。生产环境不要沿用 mock CLS，也不要关闭环境文件 ACL 严格校验。受管控的 Windows 沙箱若拒绝 `SetAccessControl`，仅可在本地联调配置中设置 `ONCALL_ENV_ACL_STRICT=false`，脚本会记录告警后继续启动。

### Linux/macOS 开发运行

```bash
git clone https://github.com/relievedkk/ai-oncall-diagnosis-platform.git
cd ai-oncall-diagnosis-platform
python3 -m pip install uv
uv sync --frozen
cp .env.example .env
# 编辑 .env，填写 DASHSCOPE_API_KEY
uv run python app/local_env.py --env-file .env
make init
```

`make init` 启动组件、等待就绪并上传示例文档。后续使用 `make start`、`make stop`、`make restart`、`make check` 和 `make status-mcp`。Windows 托管与演练验收结果不代表上述平台已完成同等部署验收。

### 单独启动组件

先准备 `.env` 与认证凭据。开发排查时，在不同终端运行原生组件，避免与现有托管实例同时占用端口：

```powershell
docker compose -f vector-database.yml up -d --build
docker compose -p oncallagent-monitoring -f monitoring.yml up -d --build

# 本地示例 CLS；官方 CLS 接入请使用 MCP 手册中的认证网关
.\.venv\Scripts\python.exe mcp_servers\cls_server.py
.\.venv\Scripts\python.exe mcp_servers\monitor_server.py
.\.venv\Scripts\python.exe -m app.server
```

`app.server` 处理 Windows 事件循环兼容性。登录 Web 后可上传 Markdown、TXT、PDF、DOCX；服务指标与日志映射配置在 `config/service_catalog.json`，接入方法见 [MCP 说明](../mcp_servers/README.md)。

## 组件与访问入口

| 组件 | 本地入口 | 说明 |
| --- | --- | --- |
| Web / 登录 | `http://localhost:9900`、`/login` | 浏览器会话认证 |
| API 文档 | `http://localhost:9900/docs` | 默认关闭，本地调试可设置 `EXPOSE_API_DOCS=true` |
| 健康与指标 | `/live`、`/ready`、`/health`、`/metrics` | 仅 `/live` 公开；其余需要认证 |
| Prometheus / Alertmanager | `localhost:9090` / `localhost:9093` | 查询指标、采集状态与告警 |
| RabbitMQ | `localhost:5672`、管理页 `http://localhost:15672` | 用户名与随机密码来自受保护的 `.env` |
| PostgreSQL | `localhost:5432` | 数据库、用户名与随机密码来自受保护的 `.env` |
| Milvus / Attu | `localhost:19530` / `http://localhost:8001` | 向量服务与管理界面 |
| CLS / Monitor MCP | `localhost:8003/mcp` / `localhost:8004/mcp` | 本地示例 CLS；官方 CLS 网关使用 3000 端口 |

数据库、消息队列和管理端口使用本地开发配置。完整栈通过 `host.docker.internal` 访问宿主机 API/MCP；外部部署需重新规划访问入口与凭据。

## 测试与质量检查

### 常规回归

```bash
uv sync --frozen --extra dev
uv run pytest -q
node --test tests/*.test.cjs
```

未配置外部依赖时，相关测试会跳过。报告测试结果时应同时给出跳过数量与启用的集成环境。

### 存储镜像与恢复验证

本次联调中，旧地址 `minio/minio:RELEASE.2023-03-20T20-16-18Z` 无法拉取。新建环境的 `.env.example` 使用 [Milvus 发布的 Compose 示例](https://github.com/milvus-io/milvus/blob/2.6/deployments/docker/standalone/docker-compose.yml)中的 `milvusdb/minio` 发行版本，并固定镜像摘要。该设置只选择对象存储镜像，项目仍使用 Milvus 2.5.10。MinIO 社区版本的分发方式已变化，生产部署需自行核实维护、授权和补丁方案。[MinIO 上游仓库](https://github.com/minio/minio)

1. **确认新装且目标数据卷为空** 时，按模板复制 `ONCALL_MINIO_IMAGE` 一项。旧配置文件中的凭据和其他参数保持原值。也可以只在本次 PowerShell 会话设置镜像。

   ```powershell
   $imageEntry = Get-Content -LiteralPath .env.example | Where-Object { $_ -match '^ONCALL_MINIO_IMAGE=' }
   $env:ONCALL_MINIO_IMAGE = ($imageEntry -split '=', 2)[1]
   docker image pull $env:ONCALL_MINIO_IMAGE
   ```

2. **已有数据卷** 时，先保留原镜像和离线备份。在隔离恢复副本上验证对象数据和向量检索，再单独安排迁移。没有设置镜像变量时，普通 Compose 沿用旧地址。切勿为了拉取新镜像清空已有卷。
3. 合成冷备演练无需访问原业务栈。它单独选择模板中的 MinIO 缺省版本，也接受显式镜像配置。其余依赖为 `postgres:16.4-alpine`、`ai-oncall-rabbitmq:4.1-hardened`、`quay.io/coreos/etcd:v3.5.18` 及 `milvusdb/milvus:v2.5.10`。运行前先准备好本地镜像。已生成的归档恢复时沿用清单记录的原镜像 ID。

启用日志落盘且直接使用 Compose 时，按[Worker 挂载验证步骤](../mcp_servers/README.md)在同一终端设置 `CLS_LOG_SPOOL_DOCKER_PATH`。Windows 快速启动、托管启动和版本切换会自动执行探针。RabbitMQ 空卷启动时需先由服务进程初始化身份文件，健康检查使用服务账号运行，不要以 root 提前运行诊断命令。

### PostgreSQL 集成测试

使用专用测试终端和独立测试数据库。以下示例从本机 `.env` 读取已生成的 PostgreSQL 配置，不在命令或文档中复制密码。首次创建测试库后先执行迁移，再启动套件：

```powershell
$localConfig = @{}
Get-Content .env | Where-Object { $_ -match '^[A-Za-z_][A-Za-z0-9_]*=' } | ForEach-Object {
    $name, $value = $_ -split '=', 2
    $localConfig[$name] = $value
}
docker exec oncall-postgres createdb -U $localConfig.POSTGRES_USER oncall_test
$env:DATABASE_URL = $localConfig.DATABASE_URL -replace '/[^/]+$', '/oncall_test'
$env:TEST_DATABASE_URL = $env:DATABASE_URL
uv run alembic upgrade head
uv run pytest -q
```

已有测试库无需再次 `createdb`；不要将测试地址指向业务数据库。`TEST_DATABASE_URL` 开启持久化与并发测试，`DATABASE_URL` 则供迁移及部分组件使用，两者在本测试终端中保持一致。

### 显式外部集成

在测试终端配置已迁移的测试库和 Milvus 连接后，可额外启用真实知识库依赖验证：

```powershell
$env:ONCALL_KNOWLEDGE_LIVE_TEST = '1'
uv run pytest tests/test_knowledge_live_dependencies.py -q
```

Docker Desktop 可用时，可验证隔离冷备恢复与 Worker 日志挂载权限：

```powershell
$env:ONCALL_DOCKER_TESTS = '1'
uv run pytest tests/test_ops_drill_integration.py tests/test_worker_log_permissions.py -q
```

知识库集成使用随机测试 collection；冷备测试创建独立合成数据栈，不读取业务数据库。日志权限测试使用实际 Compose 挂载，需要已构建的 Worker 镜像。演练内容和恢复验收范围见 [验证记录](windows-operations-verification.md)。

### 配置、迁移与诊断质量

```bash
uv run ruff check app oncall_ops mcp_servers tests --select E9,F63,F7,F82
uv run alembic check
docker compose -f vector-database.yml config --quiet
docker compose -f monitoring.yml config --quiet

uv run python -m app.evaluation.cli \
  --cases evals/diagnosis_cases.json \
  --results path/to/diagnosis_results.json
```

`alembic check` 需要连接已升级到当前迁移头的数据库。诊断结果文件为包含 `case_id`、`report`、`evidence` 的数组；评测是关键词和证据存在性门禁，不验证语义上的真实根因。真实使用反馈与评测结果分别统计，见 [统计口径](usage-feedback.md)。完整 CI 步骤以 [工作流](../.github/workflows/ci.yml) 为准。

## 故障排查

| 现象 | 优先检查 |
| --- | --- |
| 401 / 403 | 浏览器是否登录、会话是否过期、写请求是否携带 CSRF；机器请求使用独立 API Key |
| 聊天或上传 503 | 返回的公开错误、模型/数据库/Milvus 可用性、共享额度服务；配置错误和依赖故障分别处理 |
| API 启动失败 | `.env` 中的密钥和管理员密码、端口、数据库迁移、Milvus 向量维度；API 文档默认关闭不代表服务失败 |
| 任务长期 queued / retrying | Outbox Publisher、RabbitMQ、critical/default Worker 是否运行及队列是否有消费者 |
| 处置等待审批 | 动作状态与审批期限；机器 API Key 无审批权限；确认 `remediation.control` 有消费者 |
| Prometheus 无数据 | 目标是否 UP、认证 `/metrics` 是否可访问、容器能否经 `host.docker.internal` 访问宿主机 |
| CLS 返回零条 | 区分示例与真实日志、成功空结果与查询失败；主题索引、服务映射、上传链路是否完整 |
| 托管启动超时 / degraded | `status`、探针及 `.runtime/operations/runtime/logs/` 中的原生服务日志 |

常用诊断命令：

```powershell
docker compose -f vector-database.yml ps
docker compose -f vector-database.yml logs --tail=100 rabbitmq diagnosis-critical-worker diagnosis-default-worker outbox-publisher
docker compose -f vector-database.yml logs --tail=100 remediation-worker
netstat -ano | findstr :9900
```

先确认占用端口的进程身份，再通过其启动方式停止，避免终止其他项目的服务。Milvus schema / 向量维度不匹配时不会自动删库；需要新建 collection、重建索引并显式切换。

### 死信重放

确认任务失败原因已处理，Publisher 与 Worker 正在运行后，在部署对应的数据库配置下执行：

```bash
uv run python -m app.tasks.replay_dead_letter DIAGNOSIS_ID
```

重放在一个事务内重置任务并新增 Outbox 事件，重复请求不会重复入队；普通 broker 重投不会自动重新打开死信任务。处置动作仍受原有幂等键保护。

### 本地告警链路演练

在隔离开发环境设置 `FAULT_INJECTION_ENABLED=true` 并重启 API，用测试凭据执行：

```powershell
$headers = @{ 'X-API-Key' = $env:ONCALL_TEST_API_KEY }
Invoke-RestMethod -Method Post -Headers $headers http://localhost:9900/api/debug/fault/active
# 等待 Prometheus 规则计算及 Alertmanager 转发后检查任务
Invoke-RestMethod -Headers $headers http://localhost:9900/api/aiops/jobs
Invoke-RestMethod -Method Post -Headers $headers http://localhost:9900/api/debug/fault/resolved
```

`ONCALL_TEST_API_KEY` 应由本机环境安全注入，并与 `.env` 的 `API_KEY` 一致。测试后恢复 `FAULT_INJECTION_ENABLED=false` 并重启 API；告警触发时间取决于规则窗口和转发配置。
