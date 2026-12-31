# 第三阶段多实例部署与故障切换

本方案把同一个 Linux 镜像部署为 API、Outbox 发布器、critical、default 和 remediation 五组进程。默认各两个副本，入口只有集群内的 `oncall-api:9900`。处置始终以 Dry Run 启动。现有单机和 Compose 入口仍可独立使用。请勿让本地演示进程与生产集群共用存储、凭据或消息队列。

需要按节点核验 API 时，按[预生产只读验证](fleet.md)为受控预生产版本显式启用 `capacityReadProof`。该选项只为 API 注入实例关联信息，不创建外部网关或授予读权限。默认关闭。验证结束后恢复原配置并重新生成部署清单。

## 离线验收

在项目目录的虚拟环境执行。工具只读取传入的 JSON，既不访问 kubeconfig，也不调用 Kubernetes API。样例使用保留域名与占位镜像，只有显式指定 `--preview` 才能生成演示文件。输出路径已存在时会失败，便于留存每版清单。

```powershell
python -m oncall_ops.cluster check deploy/ha/cluster.example.json deploy/ha/nodes.example.json --preview
python -m oncall_ops.cluster render deploy/ha/cluster.example.json deploy/ha/nodes.example.json --preview --stage bootstrap --out preview-bootstrap.json
python -m oncall_ops.cluster render deploy/ha/cluster.example.json deploy/ha/nodes.example.json --preview --stage runtime --out preview-runtime.json
python -m pytest -o "addopts=" -q tests/test_cluster_ha.py
```

自动化用例覆盖缺失故障域、不可调度节点、镜像与凭据隔离、排空中的并发请求、旧主库只读、消费者消失与恢复、发布中收到 SIGTERM、心跳过期、关闭 Milvus 客户端以及替换 Pod 后的复验。附带的节点和故障情形为模拟数据。数据库并发、租约过期、旧进程越权回写与重复投递还要在独立、已完成迁移的测试库中设置 `TEST_DATABASE_URL` 后运行 `tests/test_diagnosis_persistence.py`。禁止使用生产库做故障注入。

## 上线前置条件

| 范围 | 需要平台团队提供和独立验证的内容 |
| --- | --- |
| 调度与入口 | 使用支持原生 sidecar、minDomains、nodeTaintsPolicy 的 Kubernetes 集群，建议 1.33 及以上。Linux 工作节点具有 `oncall.io/pool=ha`、唯一 hostname 与真实 zone 标签，分布在至少三个故障域。部署高可用 TLS 网关并保留 Host，支持 SSE，限流和可信代理配置在入口统一完成。默认不创建公网入口 |
| 容量 | 同一角色跨主机强制反亲和，跨区偏差最多 1。滚动时至少多一台可用主机，任一区失效后仍需容纳所有目标副本。预检按主机标签估算，实际还要核对 CPU、内存、连接池、磁盘、调度污点和 RWX 可达性。PDB 仅限制主动驱逐，不能阻止主机故障 |
| PostgreSQL | 提供带主节点隔离和自动切换的单写入口、跨区副本和仲裁、WAL 归档与时间点恢复。只读副本不能接写流量。业务库和 LangGraph 检查点统一备份与恢复。分别评估异步引擎和检查点连接池的总数，切换时主动断开旧连接 |
| RabbitMQ | 至少三个跨区节点，AMQP 与 Management 均经高可用入口，使用专用集群的根 vhost `/`。核对四条队列均为 quorum，确认各队列真实成员跨区且多数可用。保留 publisher confirm、延迟确认和死信。管理账号仅需只读队列权限 |
| Milvus 与文件 | 使用跨区集群，覆盖代理、查询副本、元数据仲裁、消息存储和对象存储。提前核对索引和加载副本。当前 Milvus 客户端走内网 19530，须由隔离网络与透明加密保护。API 需要同一 RWX PVC，支持原子重命名、持久化及 UID/GID 10001 写入，挂载在 `/app/uploads`。单个 Pod 退出不会卸载整个 collection |
| 工具和权限 | API 与两类诊断 Worker 各自配一个只监听回环地址的 monitor MCP sidecar。CLS 使用受控、跨域冗余的 HTTPS MCP 网关，不能接演示日志。部署前为各角色设置网络策略，禁止直接访问管理面，按需开放数据库、队列、DNS、监控、向量库和模型出口。每个容器只挂载需要的键和目录，默认不挂载服务账号令牌 |

将 `deploy/ha/cluster.example.json` 复制到仓库之外的发布目录。填入目标命名空间、唯一版本、基于 `Dockerfile.worker` 构建且已验证的镜像摘要、域名、版本化 Secret 与 ConfigMap 名、PVC 名、各角色副本数。外部依赖的 `failureDomains` 是平台团队对实际拓扑的声明。工具只检查声明的域数与重复值，无法证明复制健康、仲裁或存储可用。样例节点文件不得用于生产验收。

### 预置资源

在目标命名空间用平台密钥服务创建不可变、按版本命名的资源。不要把真实密钥写入发布 JSON、Docker 构建上下文或命令行。

- `migrationSecret` 只提供 `DATABASE_URL`。使用带 DDL 权限的 Alembic 账号。它与运行时身份分开，迁移时为业务账号设置必需的对象访问权限。
- `runtimeSecret` 包含 `DATABASE_URL`（SQLAlchemy 的 postgresql+asyncpg 格式）、`LANGGRAPH_CHECKPOINT_DATABASE_URL`（psycopg 的 postgresql 格式，检查点初始化所需权限独立配置）、`CELERY_BROKER_URL`、`RABBITMQ_DEFAULT_USER` 和 `RABBITMQ_DEFAULT_PASS`。按连接驱动分别配置 TLS 与证书校验，核验故障切换后的证书名称。对连接 URL 内的保留字符进行百分号编码。
- 同一运行时 Secret 还要包含 `API_KEY`、`ALERTMANAGER_WEBHOOK_TOKEN`（两者均至少 32 位且互不相同）、`ADMIN_USERNAME`、`ADMIN_PASSWORD`（至少 12 位强口令）、`MCP_CLS_TOKEN`、`DASHSCOPE_API_KEY` 以及非空团队目录 `organization.json`。参考 `config/organization.example.json`。初始管理员仅在账号不存在时创建，轮换密码要走账号管理流程。团队授权变更期间先隔离旧版流量，避免新旧目录并存导致权限不一致。
- `catalogConfigMap` 提供 `service_catalog.json`。用 `python -m app.services.catalog_schema <文件>` 校验并人工核对服务归属和监控目标。镜像拉取身份、根证书、PVC 与 TLS 网关由所在平台管理。
- `prometheusURL` 填写可从集群访问的 Prometheus HTTPS 基地址，不带 `/api/v1`。API 直接查询服务指标与 SLO，两类诊断 Worker 的告警工具也会直接查询。部署清单将同一地址注入这三个角色和各自的 monitor 容器。放行这些 Pod 到只读监控入口的流量，核对即时查询、区间查询和告警查询权限。回环端口 8004 仅供 MCP 工具调用。

## 按阶段发布

以下示例由有权限的发布人员在预生产环境执行。从仓库外的安全目录传入配置。这里用 `cluster.json`、`nodes.json` 和 `oncall` 命名空间说明。发布前核对当前上下文，暂存上版清单与配置，确认已有可恢复备份。禁止并发执行两个版本的迁移。

```powershell
kubectl config current-context
kubectl get nodes -l oncall.io/pool=ha -o json | Set-Content -Encoding utf8 nodes.json
python -m oncall_ops.cluster check cluster.json nodes.json
python -m oncall_ops.cluster render cluster.json nodes.json --stage bootstrap --out bootstrap.json
python -m oncall_ops.cluster render cluster.json nodes.json --stage runtime --out runtime.json
kubectl apply --dry-run=server -f bootstrap.json
kubectl apply --dry-run=server -f runtime.json
```

每步失败立即停下排查。先运行 `kubectl apply -f bootstrap.json`。Job 依次运行 Alembic、声明队列、核对团队目录和可写数据库、初始化检查点、管理员和向量集合。只有 `kubectl -n oncall wait --for=condition=complete job/oncall-bootstrap-版本号 --timeout=16m` 成功，且已确认新旧应用与数据库兼容，才执行 `kubectl apply -f runtime.json`。Job 的版本号替换为配置里的 release。发生不兼容迁移时必须安排停写维护窗口。

```powershell
kubectl -n oncall rollout status deployment -l app.kubernetes.io/name=oncall --timeout=50m
kubectl -n oncall get pods -l app.kubernetes.io/name=oncall -o json | Set-Content -Encoding utf8 pods.json
python -m oncall_ops.cluster audit cluster.json nodes.json --pods pods.json
```

审计会拒绝混合版本、未就绪、同主机、同区或副本缺失的结果，同时核对 API 和两类诊断 Worker 的 monitor 常驻容器及镜像摘要。重新扩容后要更新节点快照。每次只放行少量测试流量，确认登录、团队授权、诊断持久化、SSE 重连、服务监控与 SLO、文件跨实例读取和 Dry Run 执行记录，随后逐步提高流量。

## 故障演练与回退门槛

| 故障 | 自动行为与验收信号 |
| --- | --- |
| API 主动退出 | preStop 写入 Pod 私有排空标志并等 12 秒，`/ready` 返回 503，`/live` 保持 200。新业务写入和事件流收到 503 与 Retry-After，已接纳请求可继续执行。Uvicorn 最长等 150 秒，Pod 总宽限 200 秒。意外掉电不执行钩子，客户端按任务标识重新查询，禁止无条件重放写操作 |
| 主库切换 | 就绪探针并行检查 PostgreSQL 是否可写、Milvus 和两类诊断队列的消费者。旧主库降为只读时移除连接池，其他进程的 SQLAlchemy 连接最长复用 60 秒。确认写端唯一、旧端已隔离且新连接成功，再放行。检查点池单独核验，必要时逐实例重启 |
| 发布器或 Worker 退出 | 发布器 SIGTERM 后完成当前批次并停止领取。Worker 由 Celery 温和退出，预留 1920 秒。进程丢失后由消息重投、数据库租约与定期扫描接管。验证旧 owner 无法覆盖新结果，同一诊断只有一个有效结果。可能重复投递，外部动作必须保持幂等，未知结果先对账 |
| 网络或队列故障 | 发布器就绪表示近期能完成数据库轮询，不保证每次消息确认成功。Worker 就绪依赖启动信号与最近 20 秒心跳，长时间无心跳才触发重启。就绪状态不会阻止 Celery 消费。独立核对管理端消费者、Outbox 最老等待、死信与失效租约。处置队列独立告警，不影响诊断入口 |
| 单机或整区故障 | 在隔离环境依次演练单 Pod、单节点及单区失效，记录首个失败、摘流、首个成功写入、队列恢复和末次重复投递时间。每轮恢复原拓扑后再进入下一轮。对比任务与事件 ID、上传清单和检查点，测量 RTO/RPO，核查有状态依赖的仲裁与备份 |

Prometheus 对每个 API Pod 独立采集，保留 `job="ai-oncall-agent"`，使用授权凭据和受信任 Host。平台告警 `PlatformAPIHighErrorBudgetBurn` 只统计匹配 `/api/.*` 的请求，以 99.9% 为目标，5 分钟和 1 小时的 5xx 比率同时超过 1.44%、各自至少 100 和 1000 次请求并持续两分钟，路由至独立运维通道。全站 `HighHTTPErrorRate` 原有门槛仍保留。低流量、无采样、入口层拦截和完全失联需要独立探测。默认 operations-local 只留在本地，生产必须接入独立通知并验证送达。

出现副本不达标、越权、重复副作用、发布积压持续增长、错误预算快速消耗或数据不一致时立即停止放量。先隔离异常版本并保留证据。若数据库向后兼容，使用归档的上版 runtime 清单连同对应 Secret、ConfigMap 重新发布，然后重新审计。若不可兼容，先停写、排空消费者并隔离旧主库，将数据库和检查点恢复到新环境的一致时间点，恢复 RWX 文件与 Milvus 快照或重建索引。核对 Outbox、队列、死信和处置回执后再切流，不能直接回放所有消息或自动执行降级 DDL。单机备份工具不负责这些托管集群的恢复。

本次离线验证没有连接生产基础设施，没有测得实际 RTO、RPO 或生产容量。Kubernetes 准入、镜像运行、密钥权限、依赖真实切换、备份恢复和通知送达均须另行验收。
