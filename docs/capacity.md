# 容量压测与发布前核验

[第四阶段大纲](phase-four.md) · [隔离故障演练](pilot-drills.md) · [高可用](high-availability.md) · [服务目标](reliability.md)

多进程、隔离容器、监控投递与按真实节点身份核验的预生产只读方案见[本地联调与跨节点验证](fleet.md)。以下保留单目标分档工具的口径。

## 先选择验证范围

| 范围 | 每个周期 | 能回答的问题 |
| --- | --- | --- |
| `run` 原 Webhook 隔离写入 | 首次 firing、重复 firing、按任务查询工作台、读取详情、发送恢复，共 5 个 HTTP 请求 | 认证、路由、查询、去重、恢复和 PostgreSQL 事务在指定到达率下是否稳定 |
| `run --business-source` 业务来源隔离写入 | 同样的 5 个请求，通过 `/api/alerts/sources/staging-capacity`，使用即用即弃的令牌和合成目录 | 增加来源凭据、规则、服务映射及来源持久化检查后的写入与查询表现 |
| `read` 授权预生产网关 | GET 工作台与任务列表各 1 次，单次最多取 1 条记录 | 经过 DNS、TLS、网关和部署实例后，固定读路径的延迟和错误率能否满足预设门槛 |

三种模式均不测量完整诊断吞吐。相互之间不可复用基线。发布前需要另行观测真实队列交付、Worker 处理、SSE、模型配额、故障接管和积压排空。工具没有面向线上目标的 HTTP 写入模式。

## 本机隔离测试

使用专用 PostgreSQL 实例，预先创建名为 `oncall_capacity` 的空库，允许测试角色创建 schema。将 `TEST_DATABASE_URL` 和 `DATABASE_URL` 设置成同一条测试 DSN。只接受 `postgresql+asyncpg://测试账号:编码后的测试密码@127.0.0.1:端口/oncall_capacity` 格式。主机必须是 IPv4 回环地址，不带额外连接参数。先在独立代码副本准备迁移，禁止指向开发库、生产库或它们的端口转发。

```powershell
# TEST_DATABASE_URL 由隔离环境注入，先核对该变量指向专用测试库
$env:DATABASE_URL = $env:TEST_DATABASE_URL
$env:DATABASE_AUTO_CREATE = 'false'
python -m alembic upgrade head
python -m alembic check

# 小流量验证。报告文件不能已存在
python -m oncall_ops.capacity run --confirm oncall_capacity --rates 5 --seconds 2 --workers 8 --warmup 2 --out smoke.json

# 业务接入专用路径。每次使用临时来源、凭据和服务目录，实测阶段每档至少 10 个周期
python -m oncall_ops.capacity run --business-source --confirm oncall_capacity --rates 2,5 --seconds 10 --workers 8 --warmup 3 --out source-baseline.json
python -m oncall_ops.capacity run --business-source --confirm oncall_capacity --rates 2,5 --seconds 10 --workers 8 --warmup 3 --baseline source-baseline.json --out source-repeat.json

# 原 Webhook 完整阶梯。保持环境和参数一致，第二次传入首次通过的报告
python -m oncall_ops.capacity run --confirm oncall_capacity --rates 2,5,10,20 --seconds 10 --workers 8 --warmup 3 --p95-ms 500 --max-error-pct 1 --out baseline.json
python -m oncall_ops.capacity run --confirm oncall_capacity --rates 2,5,10,20 --seconds 10 --workers 8 --warmup 3 --p95-ms 500 --max-error-pct 1 --baseline baseline.json --out candidate.json
```

1. 控制程序检查专用库名、双 DSN、计划、输出路径和基线。子进程只继承必需的运行环境和两条测试 DSN，切入新建的临时目录后加载应用。临时认证凭据每次生成，关闭处置、检查点及行内执行。仅启动进程内 ASGI 路由与真实鉴权中间件，使用 HTTPX 直连该应用，无网关和外部模型。
2. 核对数据库实际监听地址和库名，拒绝并发演练、其他客户端、残留压测 schema，以及存在任务、Outbox、用户或对话的数据库。公有 schema 应已完成 Alembic 迁移。每次新建 `capacity_<run_id>` schema，从当前 SQLAlchemy 模型初始化测试表，单独的连接池只搜索此 schema。已部署的 Publisher、Worker 和业务写入均不应连接此库。
3. 每五个新周期中一个为 critical，其余为 warning。每轮向原生 Alertmanager 入口发送同一指纹与起始时间的两次 firing，检查受理 ID 一致、工作台唯一记录及详情通知数，再发送 resolved。每档按测试服务核对所有任务、恢复时间、通知计数、待发消息数、投递次数和优先级路由。业务来源模式还核对 staging 环境、来源名和目录版本格式。预热样本单独统计，压测期间各档数据留在同一私有 schema，后续档位包含前期积压。
4. 程序仅删除自己新建的表与私有 schema，禁止级联删除其他对象。完成后核对 `cleanup_verified`。遇强制终止或清理失败，先停测并在这台专用实例根据 `run_id` 核对残留，使用新的隔离实例继续。工具不会自动清除前次演练留下的数据。

## 授权预生产只读测试

只在有明确授权和维护窗口的预生产网关启用。网关管理员先部署专用访问控制，并约定固定时间窗口、目标主机、流量上限和停测负责人。

- 主机名必须以 `staging.` 或 `preprod.` 开头，只接受 HTTPS 默认端口。环境变量 `ONCALL_CAPACITY_READ_ORIGIN` 需要与 `--confirm-host` 确认的主机精确匹配。示例值为 `https://staging.oncall.example`，不带尾斜杠。保持系统证书校验，禁止自动跳转、代理继承和 Cookie 重放。
- 在授权窗口使网关对 `GET /live` 和两个只读端点返回 200，并附加 `X-Oncall-Capacity-Read` 响应头。标识由网关设置，客户端通过 `ONCALL_CAPACITY_READ_MARKER` 预置期望值，长度 32 至 128 个字母、数字、连字符或下划线。每档先无凭据握手，通过后才发送令牌。该标识用于环境确认，不承担身份认证。
- 通过密钥管理设施注入 `ONCALL_CAPACITY_READ_TOKEN`，使用 32 至 512 个 ASCII 字母、数字或 `._~-` 的短期凭据。网关只将此 Bearer 令牌映射至对授权测试服务的只读身份，限制到 `GET /api/aiops/workspace?limit=1` 与 `GET /api/aiops/jobs?limit=1`。不要复用全局 API Key、Webhook 口令或模型密钥。网关关闭响应压缩，响应体限制为 128 KiB。报告只保留计数和耗时，不保存响应明细、目标原文或令牌。
- 网关启用额外的速率限制和来源限制。请求认证异常、超时、重定向、环境标识变化、限流或响应结构不符时停止新周期。在途请求会收尾。紧急时先由网关撤销令牌和放行规则，压测端 Ctrl+C 结束进程。测试结束立即撤销临时授权。

```powershell
# 仅在获准的预生产网关完成配置后运行。命令中的示例主机需替换
python -m oncall_ops.capacity read --confirm-host staging.oncall.example --rates 1,2 --seconds 10 --workers 2 --warmup 2 --out gateway-read.json
```

## 验收口径

| 参数或字段 | 含义 |
| --- | --- |
| `--rates` | 每秒计划到达的业务周期数，严格递增，最多 10 档。本机每档 1 至 200，预生产 1 至 5 |
| `--workers` | 同时运行的周期上限，并非部署的 Celery Worker 数。本机 1 至 64，预生产 1 至 4 |
| `--seconds` / `--warmup` | 各档计划发压 1 至 300 秒，可选首档预热 0 至 30 秒。总发压本机至多 900 秒、20000 周期，预生产至多 120 秒。准备、收尾、握手与事后核对另外计时 |
| `--timeout-ms` | 单个请求超时。默认 3000 毫秒，本机上限 10000，预生产上限 5000 |
| `--p95-ms` | 每条固定路径的 P95 上限，默认 500 毫秒。首次冷连接可能影响预热值，预热只记录 P95，仍需完成、无饱和且通过一致性核对 |
| `--min-cycles` / `--max-error-pct` | 默认每档至少 10 个完成周期，错误请求不超过 1%。任务与持久化一致性必须全部通过，即便请求错误率未超限。本机累计至少 3 次失败且错误率超标时提前停止，认证、结构或传输错误立即停止 |
| `planned` / `started` / `dropped` / `unissued` | 目标周期、实际开始、饱和丢弃、提前停止未发出。后三者之和等于计划。调度超过一个间隔或并发耗尽就丢弃，不事后集中补发。丢弃即档位失败，达到 10% 且至少三次时中止继续发压 |
| `scheduler_drops` / `concurrency_drops` / `max_lag_ms` | 调度晚一个周期以上、准时但无空闲并发槽分别计数，两者合计等于 dropped。最大调度延迟按毫秒记录。发压端和本机 ASGI 共用事件循环，需与 CPU、数据库和独立负载机观测交叉分析 |
| `rps` / `cycles_per_second` | 发出的 API 请求次数或完整成功周期数除以该档实际耗时。计入末尾在途收尾，不计入事后核账 |
| `routes` / `failures` | 分路径请求数、成功数、错误数、限流与超时数。P50、P95、P99 按全部已发请求的最近秩取值，含失败耗时，零样本返回空。只保留前 10 个失败的路径与错误码 |
| `peak_in_flight` / `cpu_seconds` / `peak_pool_connections` | 并行周期峰值、压测进程 CPU 秒和本机测试连接池峰值。CPU 包括本机发压开销，不含数据库进程。预生产模式只反映客户端资源，需与网关和服务监控交叉核对 |
| `audit.pending` | 未消费的已提交消息。本机故意保持队列静止，每个完整周期预期恰好一条待发消息。预生产只读档位不检查数据库积压 |
| `highest_passed_rate` | 已通过的最高实测档位。取决于机器、数据库、负载模型和样本量，不能当成线上并发上限 |
| `comparison` | 仅接受同模式、同计划且完整通过的基线。运行环境记录不同则标记不可比。差值为本次减基线，错误率差按百分点，P95 差按毫秒。对照时另需人工确认硬件、网络、版本和竞争负载是否一致 |

退出码 0 表示本次全部档位通过，1 表示某项门槛或运行保护阻止通过，2 表示参数、输出或基线不合格。报告采用新文件写入，拒绝覆盖原件。验收时保留失败档位，在队列、模型和数据库监控上核对饱和原因，禁止只挑高吞吐片段。可在工作台的容量报告页面打开本地 JSON 文件进行检查。

正式放量前请结合[故障演练](pilot-drills.md)在同规格预生产系统另测真实入口、发布器、消息积压、任务端到端 P95、真实模型配额、取消和恢复时间。通过批次只代表当次观测环境。生产阈值须由服务负责人依据业务峰值与可接受风险共同制定。
