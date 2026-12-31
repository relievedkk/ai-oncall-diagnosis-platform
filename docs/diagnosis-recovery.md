# 诊断任务恢复与重试

Outbox Publisher 在启动时和运行期间定期扫描 PostgreSQL。任务与投递状态保存在 `diagnosis_jobs` 和 `outbox_events`。同一轮扫描还会清理超过有效期的待匹配恢复记录，限每轮 256 条，不计入修复任务数。

## 部署顺序

1. 在维护窗口暂停新诊断，先停止所有旧版 Publisher，等待旧版诊断 Worker 正常退出。旧版 Publisher 不识别新死信格式，旧版 Worker 不校验重试消息中的尝试次数。
2. 在可恢复备份完成后，使用新版代码在目标库执行 `uv run alembic upgrade head`。本版的 `uv run alembic current` 应显示 `20261230_0017`。0013 新增[交接记录表](handoff.md#存储与升级)，0014 新增[复盘和用量字段](incident-reviews.md#成本容量和升级)，0015 增加[告警通知统计、处置前后的诊断尝试轨迹与静默历史](reliability.md)。0016 新增[业务来源](business-sources.md)、证据轮次、分来源静默和[复核与评测表](field-cases.md)。0017 增加[待匹配恢复表及到期索引](reliability.md#乱序通知)，安装新版 API 和 Publisher 前需要完成迁移。请先在隔离环境确认目录预检、依赖锁文件和组织配置。
3. 同步更新 API、诊断与处置 Worker、Publisher、监控和日志 MCP 进程以及监控规则。Compose 从 `vector-database.yml` 的 `diagnosis-environment` 传入配置，其他启动方式使用相同的环境变量。确保队列名称和重试上限一致。
4. 启动新 Worker，确认两个诊断队列都有消费者，再启动新版 Publisher。用测试账号确认工作台可查、共享任务可认领、备注可读后恢复接入。不要让旧 Worker 消费带有 `:after:` 的新消息。

回滚时先暂停接入，保留新版 Worker 和 Publisher 直至新格式的 Outbox 和队列消息处理完毕。再停止新版 Publisher，排空并停止 Worker，按[发布回滚手册](windows-operations.md)核对旧版的数据库兼容性。回退 0017 会清除待匹配的提前恢复时间，请先核实上游是否仍有迟到通知。已入库的任务和报告不受此次降级影响。回退 0016 前先排空独立来源，停止新评测和真实处置入口，单独保存来源映射、复核记录和冻结文件。回退会移除任务来源及证据轮次，删除来源专属静默、复核决定、评测批次和对照结果。旧版不能区分预生产和生产，须在隔离副本核实历史任务范围，避免将预生产数据用于生产统计或处置。回退 0015 会删除告警计数、最后通知时间、执行轨迹和全部静默历史。回退 0014 会删除复盘和用量字段，回退 0013 会删除交接记录。降级前先独立导出相关记录。旧版缺少团队隔离时，应先限制接入范围，避免扩大可见性。

## 处理规则

发布失败的日志与待投递记录仅保留阶段和异常类型。`prepare` 表示消息准备，`broker` 表示发送到代理，`confirmation` 表示发布后写回状态。最后一种失败仍可能已经投递，先通过同一诊断 ID 的执行轨迹判断是否重投。

| 场景 | 行为 |
| --- | --- |
| `running` 租约仍有效 | 保留当前执行权。并发重复消息结束后由当前 Worker 继续执行。 |
| `running` 租约已过期或缺失 | 回收旧令牌，在一个事务内改为 `queued` 并补投 `diagnosis.recovered`。已达到上限则进入死信。 |
| 正常执行失败 | 在一个事务内撤销旧令牌，写入 `retrying` 和延时事件 `diagnosis.retry`。首次等待 10 秒，之后依次等待 20、40、80、160 秒，最长 300 秒。 |
| 旧版本的 `retrying` 任务 | 等待超过配置时长且本轮没有重试事件时，按过期诊断处理一次。默认留出 60 秒宽限期，避免覆盖旧版最长 300 秒的倒计时。 |
| 诊断消息处于 `pending` 或 `publishing` | 先由现有 Outbox 发布逻辑处理。收到发布确认但本轮尚未被消费的重试消息也不会因排队时间过长而重复补投。 |
| 自动执行预算耗尽 | 在一个事务内改为 `dead_lettered` 并写入死信事件，由 Publisher 投递到 `diagnosis.dead-letter`。 |
| 已完成、已失败、已中断、已进入死信或普通排队任务 | 扫描器跳过。处置队列和处置审批不参与扫描。 |

告警重复到达时，处于 `interrupted` 状态的任务可以通过 Webhook 重新排队。该路径会清除旧令牌并检查自动执行预算。只有人工死信重放可显式再授权一次。

数据库行锁和 `FOR UPDATE SKIP LOCKED` 让多个 Publisher 可同时工作。对每个诊断，开始执行时才递增 `attempt_count`。重试、补投、同一消息重复出现都不会清零已持久化的模型调用次数和输入预算。旧执行令牌不能再提交证据、检查点或最终报告。新 Worker 在检查点仍有待执行节点时恢复执行。

任务消息沿用 `critical` 和 `default` 路由。RabbitMQ 发布确认与 PostgreSQL 提交分属不同系统，故障边界上仍可能出现重复投递。重试和回收消息的任务 ID 包含上次尝试次数。领取事务会拦截过时消息，避免重复消息提前触发下一轮重试。

当领取事务或失败状态无法持久化时，Worker 使用单独的 Celery 投递重试，退避从 10 秒增长到 300 秒。投递次数达到上限后，Worker 最多等待 60 秒，再请求 RabbitMQ 重新入队，避免持续断库期间快速反复投递。等待会占用该 Worker 槽位。请及时恢复数据库，并检查 RabbitMQ 的重复投递限制与死信策略。早于领取的投递失败不占用诊断执行预算。

## 参数

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `DIAGNOSIS_LEASE_SECONDS` | 90 | 每次成功续租后的租期 |
| `DIAGNOSIS_HEARTBEAT_SECONDS` | 30 | 续租间隔，应明显短于租期 |
| `DIAGNOSIS_RECOVERY_INTERVAL_SECONDS` | 15 | 每轮回收扫描的间隔，支持 1 到 3600 秒 |
| `DIAGNOSIS_RECOVERY_BATCH_SIZE` | 20 | 每个 Publisher 每轮最多处理 1 到 100 条 |
| `DIAGNOSIS_DELIVERY_MAX_RETRIES` | 12 | 数据库不可用时单独的投递重试上限，支持 1 到 100 次 |
| `DIAGNOSIS_RETRY_STALE_SECONDS` | 360 | 兼容旧重试的等待时间，支持 301 到 86400 秒 |
| `CELERY_TASK_MAX_RETRIES` | 5 | 首次执行之后可自动重试的次数，设为 0 时首次失败即进入死信 |

扫描与发布共用一个事件循环。扫描频率受轮询间隔、数据库连接、RabbitMQ 发送耗时和前序积压影响，配置值不代表恢复时限。多个主机需保持时钟同步。

## 值班检查

1. 观察 `oncall_diagnosis_expired_leases`。持续两分钟大于零会触发 `DiagnosisExpiredLeases`，路由到运维渠道，避免触发额外的模型诊断。
2. 检查 Publisher 是否运行、数据库连接是否恢复、待发 Outbox 是否积压、对应队列是否有消费者。发送过程中断的 Outbox 锁在五分钟后可重新领取。队列指标过期时先排查采集链路。
3. 确认最新的任务状态、执行次数、已使用的模型预算和最近错误。对于已经进入死信的任务，修复故障后可执行 `python -m app.tasks.replay_dead_letter DIAGNOSIS_ID`。手工重放允许重新领取一次，保留历史尝试次数和模型预算。若自动重试预算已耗尽且再次失败，任务会重新进入死信。命令不会删除 RabbitMQ 中的历史死信。

## 回归测试

在独立测试环境中运行 `python -m pytest tests/test_diagnosis_recovery.py`。将 `TEST_DATABASE_URL` 指向已迁移的空白 PostgreSQL 测试库后，可运行 `python -m pytest tests/test_diagnosis_persistence.py` 检查事务、跳锁、并发恢复和轮询报告的时机。数据库测试会执行恢复扫描，不能使用业务数据库。Prometheus 规则测试可在 `monitoring` 目录执行 `promtool test rules operations-rules.test.yml`。
