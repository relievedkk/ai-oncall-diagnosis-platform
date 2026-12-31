# 值班试点的容量与故障演练

本手册用于无业务数据的独立测试环境。所有任务、文档和账号使用合成数据。不要借用生产数据库、队列、卷、上传目录、密钥或外部通知接收人。处置保持 Dry Run，将模型和日志供应商指向测试替身，禁止向付费接口发请求。没有隔离的依赖环境时，只进行第一节的离线回归。

## 1. 离线故障回归

在无部署配置的独立代码副本中使用 Python 3.11–3.13 和项目测试依赖。以下命令不要求 Docker、真实数据库或供应商凭据。测试使用内存仓库、模拟时钟、向量存储和 HTTP 替身。

```powershell
$env:DASHSCOPE_API_KEY = 'local-drill-dummy'
$env:AUTH_ENABLED = 'false'
$env:TEST_DATABASE_URL = ''
python -m pytest -o "addopts=" -q -m "not integration" `
  tests/test_pilot_drills.py tests/test_diagnosis_reconnect.py `
  tests/test_diagnosis_recovery.py tests/test_queue_observer.py `
  tests/test_index_atomicity.py tests/test_vector_availability.py `
  tests/test_model_protection.py tests/test_shared_model_quota.py tests/test_shared_quota_api.py
```

另开独立终端做后续实验，避免继承本节的本地认证设置。2026-12-29 本地离线组 72 项通过，2 项外部集成测试因标记被排除。新增用例在同一任务上阻塞 32 个订阅读取，取消 8 个后让其余 24 个收到同一终态，核对并发数归零、轮询计数和单条 Outbox。另一用例模拟断库后重新订阅。该结果验证恢复逻辑和埋点，不代表系统能承受的实际吞吐量。

## 2. 隔离环境逐级加压

1. 准备独立 PostgreSQL、RabbitMQ、Milvus、API 和 Worker，配置只供本次使用的目录、采集目标与告警接收器。校验数据库迁移、双队列消费者、`/live`、认证 `/ready`、`/metrics` 及采集时间。记录版本、CPU、内存、API 进程数、数据库连接池、Worker 并发和各级预算。
2. 在独立测试机上经合成 Alertmanager Webhook 创建固定的一组测试任务，使用唯一指纹和起始时间。首次仅创建一条，再原样重复一次，期望返回同一个任务编号。在任务成组开始前确定本次最多创建多少条、最长持续多久，以及允许的延迟或错误上限。
3. 先保持单个任务运行，使用有权限的测试客户端订阅 `GET /api/aiops/jobs/{diagnosis_id}/events`，再分别用 1、4、8、16、32 个独立订阅连接观察同一任务。第二轮改成不同任务、每个任务一个订阅，固定事件写入频率。每档至少持续一个完整 5 分钟观测窗，期间记录连接成功率、首事件和末事件时间、调用次数、连接池等待、数据库 CPU 与实际 SQL 执行量。若测试任务提前结束，单独记录持续时间，不能把空闲时段算入满载窗口。
4. 每档主动断开四分之一的订阅，用 `Last-Event-ID` 续接。校验收到的最后事件编号、任务终态和 Outbox 数。重复连接不能新增诊断。关闭全部订阅后检查订阅数与额外轮询负载回落。不要通过增加浏览器标签页假设已达到计划连接数。
5. 固定订阅档位，按小批次递增合成告警到达量。逐分钟记录真正创建的唯一任务数、进入重试和死信的数量、最老等待时长及恢复后的排空速度。发出对应 resolved 通知并核对匹配。出现持续增长的积压、读连接耗尽、未预期外部调用或超过本次上限时，立即停止新增负载并恢复依赖。先保存失败批次和告警时间，再排空隔离任务。

## 3. 监控和 SLO 判读

以下 PromQL 对每个独立采集的 API 进程求和。先限定同一环境的 `job` 与部署标签，确保每个进程只采一次。示例默认作业名为 `ai-oncall-agent`。若共享端口随机转发到不同进程，先修复采集拓扑。

| 观察项 | PromQL |
| --- | --- |
| 当前 SSE 订阅数 | `sum(oncall_diagnosis_subscribers{job="ai-oncall-agent"})` |
| 近五分钟平均每秒轮询次数 | `sum(rate(oncall_diagnosis_poll_seconds_count{job="ai-oncall-agent"}[5m]))` |
| 轮询读取 P95 秒 | `histogram_quantile(0.95, sum by (le) (rate(oncall_diagnosis_poll_seconds_bucket{job="ai-oncall-agent"}[5m])))` |
| 每秒累计轮询耗时，秒/秒 | `sum(rate(oncall_diagnosis_poll_seconds_sum{job="ai-oncall-agent"}[5m]))` |
| 读耗时不超过 100 ms 的比例，示例目标 | `sum(rate(oncall_diagnosis_poll_seconds_bucket{job="ai-oncall-agent",le="0.1"}[5m])) / sum(rate(oncall_diagnosis_poll_seconds_count{job="ai-oncall-agent"}[5m]))` |
| 最老等待、过期租约 | `max(oncall_diagnosis_oldest_waiting_seconds{job="ai-oncall-agent"})` 和 `max(oncall_diagnosis_expired_leases{job="ai-oncall-agent"})` |
| 队列采集延迟，秒 | `time() - min(oncall_queue_last_success_timestamp_seconds{job="ai-oncall-agent"})` |

轮询耗时覆盖 `get_job_stream` 调用，含连接池等待和失败读取。一次轮询可能执行多条 SQL，累计耗时的秒/秒可估算同时进行的轮询数，不能直接推断数据库连接数或 SQL QPS。空闲订阅每次读取后通常等待 0.5 秒，积压翻页会连续读。按档位比对数据库侧的 SQL 和连接池观测。读次数为零时比例无定义，若采集缺失或陈旧，暂停判读队列快照。多个 API 读取同一共享队列时，队列快照不重复相加。

**权限范围**。订阅、轮询和共享队列指标面向平台运维，不能从中还原团队用量。只对有全局监控权限的人员开放这些查询。团队报表使用登录后按可见服务过滤的诊断分析，不能把平台指标与团队任务数相除，不要在时序标签中加入用户名和诊断编号。

## 4. 单故障演练矩阵

每轮只引入一种故障。先记录基线，使用测试替身或独立网络代理切换异常与正常响应，避免终止任何共享进程。每次记录故障开始、首次检测、恢复依赖、重新就绪、积压消除和通知送达的时间。

| 场景 | 注入和可观察现象 | 恢复验收与对应测试 |
| --- | --- | --- |
| PostgreSQL 瞬断 | 让一次任务轮询和一次 Publisher 扫描返回连接异常。另测领取失败与额度库不可用 | 恢复连接后订阅可续接、发布循环继续。无执行权时不扣执行次数，共享额度失败不调用模型。见 `test_pilot_drills.py`、`test_diagnosis_recovery.py`、`test_shared_model_quota.py` |
| RabbitMQ 不可用 | 第一次发布返回断连。另测管理端失联，检查采集时间停止更新 | 恢复后相同消息编号重投，按原队列路由。重复消息不重复执行，尝试预算未被重置。见 `test_diagnosis_recovery.py`、`test_queue_observer.py` |
| Worker 失联 | 阻断测试 Worker 的续租直到租约过期，观察回收扫描及等待时长 | 旧令牌写入被拒绝，未耗尽预算的任务重新排队，耗尽者进入死信。检查队列与任务终态，见 `test_diagnosis_recovery.py` 和[恢复手册](diagnosis-recovery.md) |
| Milvus 不可用 | 先发布一版合成文档，再模拟检索失败、替换插入失败和提交状态不明 | 查询明确报不可用，不能误报无文档。恢复后核对生效版本和旧版本可读性，见 `test_vector_availability.py`、`test_index_atomicity.py` |
| 模型限流 | 模拟供应商 429，覆盖 HTTP、已开始的 SSE 及共享额度冷却 | 冷却内不再持续请求，响应提供重试信息。冷却结束后恢复小流量，核对调用预算。见 `test_model_protection.py`、`test_shared_model_quota.py`、`test_shared_quota_api.py` |

## 5. 试点决策记录

至少比较完整轮班和峰值时段。按严重度分别约定入队到首次启动、入队到完成、告警登记到恢复、订阅读时延及任务成功率的目标。记录分母、时间窗、无终态数量、计量覆盖率、模型成本与已观测样本。未完成或没有恢复通知的记录单列，避免只看已成功样本。若页面显示样本截断，缩短查询范围或分别按服务计算。

若主要压力来自多人重复订阅同一任务，优先评估按任务合并轮询并保留断线游标。若不同任务也使数据库等待显著增长，再评估通知唤醒、查询计划及隔离读负载。若队列持续增加而订阅读取稳定，先检查依赖、消费者与模型额度。以首个超出约定目标的档位为边界，留出故障恢复余量并重新演练，记录负责人、结论与复测日期。
