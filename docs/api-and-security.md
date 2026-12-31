# 接口与安全约束

[返回项目首页](../README.md) · [开发指南](development.md) · [配置模板](../.env.example)

本文为接口索引与关键约束说明，请求和响应模型以 `app/api/`、`app/models/` 为准。本地需要交互式接口文档时，设置 `EXPOSE_API_DOCS=true`，重启 API 后访问 `/docs`；默认关闭 `/docs`、`/redoc` 与 OpenAPI JSON。

## 接入与评测验收权限

- `GET /api/aiops/sources/{id}/acceptance` 与 `GET /api/aiops/field/batches/{id}/acceptance` 分别返回[服务核对](business-sources.md)和[批次核对](field-cases.md)，要求管理员浏览器会话。
- `GET /api/aiops/field/public/{part}` 和 `POST /api/aiops/field/public/compare` 同样要求管理员浏览器会话。写请求校验 CSRF，比较接口只接受不超过 256 KiB 的 JSON，不保存提交内容。[文件约定](public-incidents.md)
- [跨节点只读协议](fleet.md)默认关闭。启用后，仅在约定 GET 路径上对客户端随机值 `X-Oncall-Probe-Nonce` 返回 `X-Oncall-Probe-Instance`，用于发现实例错配或缓存重放。该摘要不能证明调用者身份，不能代替 HTTPS、独立网关授权与服务端访问控制。前端加载容量文件时只做本地结构与计数核对，不能证明文件来自可信执行环境。

## 认证方式

| 调用方 | 方式 | 范围 |
| --- | --- | --- |
| 浏览器用户 | 登录后使用 HttpOnly Cookie；写请求携带 `X-CSRF-Token` | 会话权限内的业务操作；处置审批仅允许浏览器会话 |
| 自动化脚本 / Prometheus | `X-API-Key` | 机器接口调用；不能批准处置或提交用户反馈 |
| 独立业务来源 | 每个来源独立 Bearer 文件 | 限指定环境、服务和规则，可同时挂载新旧凭据完成轮换 |
| Alertmanager | 独立 `Authorization: Bearer ...` | 仅告警 Webhook，使用 `ALERTMANAGER_WEBHOOK_TOKEN` |
| 官方 CLS HTTP 网关客户端 | 独立 Bearer Token | 服务目录约束下的日志查询，使用 `MCP_CLS_TOKEN` |

API、Webhook、CLS 及 PostgreSQL/RabbitMQ/MinIO 凭据须分别配置。`app/local_env.py --provision-infrastructure` 只为新的占位符配置生成独立随机值，不输出密钥内容；`.env` 不进入 Git 或 Worker 镜像，并在 Windows 上移除继承权限，仅保留当前用户、SYSTEM 与 Administrators。

浏览器密码使用 Argon2id 哈希，会话与 CSRF 令牌仅保存摘要。普通会话默认 8 小时，保持登录默认 7 天；连续登录失败 5 次锁定 15 分钟。密码计算使用有界线程池，避免阻塞异步服务。

`ADMIN_PASSWORD` 通常只在数据库中不存在该账号时用于创建管理员，手工修改 `.env` 不会重置已有密码。旧版默认基础设施凭据必须在服务停止并完成冷备后按服务恢复流程迁移；当前版本不会提供缺少掉电恢复保证的在线轮换命令。HTTPS 部署设置 `SESSION_COOKIE_SECURE=true`。只有 API 绑定回环地址时才允许关闭认证；完整本地监控栈需要保留强认证。

## API 索引

下表的“常规认证”指浏览器会话或机器 API Key；浏览器写请求同时要求 CSRF。部分接口另有主体归属和角色校验。

| 功能 | 方法与路径 | 认证 / 约束 |
| --- | --- | --- |
| 首页 / 登录页 | `GET /`、`GET /login` | 首页需要登录或机器认证；登录页公开 |
| 登录 | `POST /api/auth/login` | 公开入口，有登录限流与失败锁定 |
| 当前账号 / 退出 | `GET /api/auth/me`、`POST /api/auth/logout` | 浏览器会话；退出需要 CSRF |
| [组织与登录](organization.md) | `GET /api/organization`，以及 `GET /api/auth/sso`、`/start`、`/callback` | 组织目录按账号过滤。企业登录入口公开，OIDC 需显式配置 |
| [服务监控](observability.md) | `GET /api/observability/services`、`GET /api/observability/services/{service}` | 只返回有权查看的服务及依赖，时间窗为 15、60 或 360 分钟 |
| [聚合与静默](reliability.md) | `GET /api/aiops/incidents`，`GET/POST /api/aiops/jobs/{id}/silence` | 服务和规则从已授权的自动任务确定。变更只接受浏览器管理员、值班员的会话和 CSRF 校验 |
| [目标与业务指标](reliability.md) | `GET /api/aiops/slo`，`GET /api/aiops/availability` | 仅可见服务，后者只允许配置了 HTTP 计数器的目录服务 |
| [执行链路](reliability.md) | `GET /api/aiops/jobs/{id}/trace` | 复用任务权限，返回脱敏阶段元数据，团队账号看不到处置分支 |
| [知识管理](knowledge-center.md) | `GET /api/knowledge`、`GET /api/knowledge/{id}`、`POST /api/knowledge/{id}/publish` 或 `/rebuild` | 受限团队账号不可访问。发布或重建前核对角色和修订值 |
| [复盘记录](incident-reviews.md) | `GET /api/aiops/reviews`、`GET/POST /api/aiops/jobs/{diagnosis_id}/review` | 按任务权限读取。浏览器值班员和管理员持有效 CSRF 才能提交 |
| [质量与成本](incident-reviews.md#统计口径) | `GET /api/aiops/insights` | 只统计可见任务。支持 `days` 和 `service` |
| 存活检查 | `GET /live` | 公开，不依赖业务组件全部就绪 |
| 就绪 / 兼容健康检查 | `GET /ready`、`GET /health` | 常规认证，检查依赖和诊断消费者 |
| Prometheus 指标 | `GET /metrics` | 常规认证；采集凭据通过 Docker Secret 传递 |
| 对话 | `POST /api/chat`、`POST /api/chat_stream` | 常规认证；后者返回 SSE |
| 清空 / 读取会话 | `POST /api/chat/clear`、`GET /api/chat/session/{session_id}` | 常规认证，聊天状态按账户隔离 |
| 上传并索引 | `POST /api/upload` | 常规认证；文件大小、类型和内容边界校验 |
| 索引允许目录 | `POST /api/index_directory` | 常规认证；仅允许 `ALLOWED_INDEX_ROOTS` 范围 |
| 创建持久诊断 | `POST /api/aiops/jobs` | 常规认证；必须提供 `Idempotency-Key`，返回 202 |
| 订阅诊断事件 | `GET /api/aiops/jobs/{diagnosis_id}/events` | 常规认证及订阅归属检查；支持事件游标 |
| 任务列表 / 详情 | `GET /api/aiops/jobs`、`GET /api/aiops/jobs/{diagnosis_id}` | 任务归属校验，列表支持 `limit`、`offset` |
| [值班工作台](diagnosis-workspace.md) | `GET /api/aiops/workspace` | 先按任务访问权限过滤，再统计和分页 |
| [交接记录](handoff.md) | `GET /api/aiops/jobs/{diagnosis_id}/handoff` | 任务归属校验，使用 `before_version` 查更早的记录 |
| 认领、释放、跟进、复核、备注 | `POST /api/aiops/jobs/{diagnosis_id}/handoff` | 值班员或管理员浏览器会话、CSRF、任务权限和当前版本。并发冲突返回 409 |
| 兼容流式诊断 | `POST /api/aiops` | 常规认证；需要可靠重连的新客户端使用创建与订阅分离的接口 |
| 处置列表 / 详情 | `GET /api/remediations`、`GET /api/remediations/{action_id}` | 常规认证；列表支持状态过滤和 1–100 的 `limit` |
| 批准 / 拒绝处置 | `POST /api/remediations/{action_id}/decision` | 仅浏览器会话 + CSRF；校验状态、期限与冻结证据 |
| [业务告警](business-sources.md) | `POST /api/alerts/sources/{id}` | 仅接受来源专属令牌，最多 1 MiB，整批校验，默认未启用 |
| [接入管理](business-sources.md) | `GET /api/aiops/sources`、`GET /api/aiops/source-activity`、`POST /api/aiops/sources/{id}/preview` | 浏览器管理员会话，预览需要 CSRF，预览不投递 |
| [样本复核](field-cases.md) | `GET /api/aiops/field`、`GET/POST /api/aiops/jobs/{id}/adjudication` | 读取受服务范围限制，复核要求未参与本轮编辑的值班员或管理员会话及 CSRF |
| [评测批次](field-cases.md) | `GET/POST /api/aiops/field/batches` 及其子路径 | 仅全局管理员浏览器会话，写入需要 CSRF。候选预测最大 2 MiB，结果按批次和版本保存 |
| 告警回调 | `POST /api/alerts/webhook` | 独立 Bearer Token；批次校验通过后可靠入队 |
| 提交使用反馈 | `POST /api/feedback` | 仅回答所属登录用户；写请求需要 CSRF |
| 反馈汇总 | `GET /api/feedback/summary` | 仅管理员浏览器会话 |
| 本地故障注入 | `POST /api/debug/fault/{state}` | 常规认证，且 `FAULT_INJECTION_ENABLED=true`；默认关闭 |

### 创建与恢复诊断

在配置好机器认证的终端中，创建任务：

```bash
curl -X POST http://localhost:9900/api/aiops/jobs \
  -H "X-API-Key: ${ONCALL_TEST_API_KEY}" \
  -H "Idempotency-Key: incident-demo-001" \
  -H "Content-Type: application/json" \
  -d '{"session_id":"incident-demo"}'
```

响应包含 `diagnosis_id` 和 `events_url`。随后订阅响应给出的地址：

```bash
curl -N http://localhost:9900/api/aiops/jobs/DIAGNOSIS_ID/events \
  -H "X-API-Key: ${ONCALL_TEST_API_KEY}"
```

恢复订阅时传入最后一个**完整应用**事件的 `Last-Event-ID`，或使用 `after_id` 查询参数。同一主体、同一幂等键和同一请求复用原任务，请求冲突返回 409；仅恢复订阅不会创建新任务。

浏览器按账户保存任务 ID、创建键和事件游标。断线采用最长 30 秒的指数退避，终态事件去重，认证失效停止重连，切换账户清理旧状态。工作台统计、列表、详情、订阅、交接和复盘使用相同的读取规则。默认模式下新手动任务仅创建身份可见，缺少归属信息的旧手动任务沿用管理员与受信机器凭据的兼容规则，自动告警在部署内共享。启用团队隔离时，受限账号仅可访问所属服务的自动任务，手动诊断、全局对话、共享知识、全局反馈、指标端点和处置接口均关闭。全局管理员和机器凭据不受服务目录限制。账号范围通过 `/api/auth/me` 的 `X-OnCall-Scope: team` 响应头告知界面，服务端独立执行访问控制。

普通对话示例：

```bash
curl -X POST http://localhost:9900/api/chat \
  -H "X-API-Key: ${ONCALL_TEST_API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"Id":"session-demo","Question":"当前系统有哪些告警？"}'
```

`ONCALL_TEST_API_KEY` 为示例环境变量，应在本机注入与部署 `API_KEY` 一致的值。不要把真实凭据写入请求示例、脚本仓库或截图。

## 模型、证据与处置边界

Agent 使用服务目录限制可查询对象，不直接持有任意命令执行器。官方 CLS 由私有 stdio 子进程接入认证网关，仅开放范围受限的 `SearchLog`；Monitor 查询已登记服务的指标。工具输出在进入模型、检查点或公开结果前经过脱敏与大小限制。

处置需要成功、非示例且归属于目标服务的观测；重启还要求准确实例，聚合指标不能授权实例重启。采集/观测时间需带时区且在允许范围内，证据缺失或冲突时拒绝授权。审批最晚在配置期限与证据有效期中的较早时间过期；审批和首次执行领取时再次校验。旧快照缺少校验元数据不能用于新执行，已启动动作保留恢复路径。

处置模式与执行 adapter 分开配置：

| `REMEDIATION_MODE` | 行为 |
| --- | --- |
| `off` | 禁止创建处置 |
| `dry_run` | 运行控制链并模拟动作 |
| `assisted` | 允许的动作需要人工审批 |
| `guarded_auto` | 仅 Policy 明确放行的低风险动作可自动执行 |

默认 `REMEDIATION_ADAPTER=dry_run`。仅当管理员配置 `scale_https` 和 `assisted`、服务显式授权且审批通过时，独立 Worker 才能向受信控制端请求增加一个副本。其他写入动作均被拒绝。详见[处置中心与真实扩容接入](controlled-remediation.md)。

处置 API 不提供公开创建、执行、重试或回滚入口。模拟审批使用 `{"decision":"approve"}`，真实扩容还需传 `"confirm_service":"目标服务名"`。两类提案均可用 `{"decision":"reject"}` 驳回。过期、缺失和状态冲突分别返回 410、404 和 409。详情仅返回有长度上限的冻结证据与审计结果，不公开预检载荷、回滚凭据、Worker 标识或敏感执行器字段。

## 持久化与一致性约束

- **诊断所有权**：步骤、证据、报告、预算及检查点写入均校验当前领取身份；旧 Worker 不能覆盖新执行者结果。浏览器断开不会取消已入队任务。
- **检查点数据库**：诊断检查点和业务数据必须连接同一实际 PostgreSQL 数据库并解析同一 `diagnosis_jobs` 表，写入在同一事务中锁定任务。不同数据库或影子表配置拒绝运行；聊天检查点可单独配置数据库。
- **知识库版本**：参与读写的进程共享 PostgreSQL 协调锁与版本记录。替换遵循新向量写入、flush、版本切换与旧数据清理；不宣称 PostgreSQL 与 Milvus 间存在分布式原子事务，外部写入者也必须遵循协议。
- **账户与历史**：聊天检查点按账户隔离，诊断检查点按任务隔离；旧的未命名空间聊天记录不会自动并入新账户。浏览器历史保存在当前浏览器的用户命名空间，退出或切换账户时阻止旧请求恢复界面。

## 关键配置

完整默认值以 [.env.example](../.env.example) 和 [配置模型](../app/config.py) 为准，修改后重启对应 API/MCP/Worker。

| 配置组 | 关键字段 / 默认值 | 作用 |
| --- | --- | --- |
| 模型 | `DASHSCOPE_API_KEY`、`DASHSCOPE_MODEL`、`LLM_REQUEST_TIMEOUT` | 模型凭据、型号和请求期限 |
| 模型数据 | `MODEL_MAX_INPUT_BYTES=65536`、`TOOL_RESULT_MAX_BYTES=16384` | 输入与工具证据大小上限 |
| 单次诊断预算 | `DIAGNOSIS_MAX_MODEL_CALLS=24`、`DIAGNOSIS_MAX_MODEL_INPUT_BYTES=262144` | 跨重试持久计量 |
| 跨进程配额 | `SHARED_MODEL_QUOTA_*` | 同供应商账户共享并发、分钟调用数与输入字节预算；托管入口强制启用 |
| 证据时效 | `REMEDIATION_EVIDENCE_MAX_AGE_SECONDS=600`、`REMEDIATION_EVIDENCE_CLOCK_SKEW_SECONDS=30` | API 与所有 Worker 保持一致 |
| 处置控制 | `REMEDIATION_APPROVAL_EXPIRY_SECONDS=900`、`REMEDIATION_DEFAULT_COOLDOWN_SECONDS=900` | 审批期限与冷却时间 |
| 持久化与队列 | `DATABASE_URL`、`CELERY_BROKER_URL`、`LANGGRAPH_CHECKPOINT_*` | 数据库、消息队列与恢复状态 |
| 知识库 | `MILVUS_*`、`SERVICE_CATALOG_PATH`、`ALLOWED_INDEX_ROOTS` | 向量连接、服务映射和目录范围 |
| 上传 | `MAX_UPLOAD_BYTES=10485760`、`MAX_ARCHIVE_UNCOMPRESSED_BYTES=52428800` | 文件与解压后内容上限 |
| 请求边界 | `MAX_REQUEST_BODY_BYTES=12582912`、`REQUEST_BODY_TIMEOUT_SECONDS=15` | 实际请求体大小与总读取期限 |

共享额度不可用时拒绝新模型调用；额度耗尽返回 429 和 `Retry-After`，服务故障返回 503。已启动 SSE 通过错误事件传递 `error_code`、`retry_after`。共享额度限制不覆盖 embedding，不是供应商精确 Token/金额计费；租约到期也不代表远端请求已立即停止。HTTP 入口限流仍包含单进程实现，多实例部署需结合网关控制。

生产迁移应设置 `DATABASE_AUTO_CREATE=false`，在专用发布步骤执行 `uv run alembic upgrade head`。应用回滚不执行 schema 降级，不用旧备份覆盖新增业务数据；版本兼容检查和维护顺序见 [运行手册](windows-operations.md)。
