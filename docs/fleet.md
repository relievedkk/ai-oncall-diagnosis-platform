# 本地联调与跨节点容量验证

管理员从「容量压测」导入 JSON 报告。浏览器在本地解析一个不超过 1 MiB 的文件，不向服务端发送文件，不从报告读取命令、凭据或目标。原来的[分档压测](capacity.md)保持兼容。

| 选择 | 验证目标 | 不涵盖 |
| --- | --- | --- |
| `oncall_ops.sandbox` | 本机 Linux 容器，实际监控、接收、发布、RabbitMQ、消费、复盘、双实例 HTTPS 读取 | 独立物理主机、线上模型、真实客户故障、日志服务 |
| `oncall_ops.fleet ingress` | 两个回环 API 进程、监控程序、业务告警与恢复入库 | 消费与模型，保留一条未发布的 Outbox 记录供核对 |
| `oncall_ops.fleet lab` | 多个独立 Uvicorn 进程、HTTP 接入、幂等和恢复，共享隔离 PostgreSQL | 跨机链路、真实队列、Worker 和模型吞吐 |
| `oncall_ops.fleet read` | 已授权预生产节点的只读吞吐、控制任务一致性、客户端摘流与恢复 | 写入、重启、实际断网、数据库主从切换和全链路吞吐 |

## 如何定位漏发

报告按每个正式阶段分别计数。任何并发跳过、调度跳过或未发起都会阻止通过，即使所有已发 HTTP 请求都成功。新报告还给出完整成功周期的 `cycle_p95_ms` 与 `cycle_max_ms`，单个请求的耗时另计。若跳过计划周期，`first_drop` 记录首次跳过的零起始序号、原因、在途周期数和当时尚未返回的请求。请求仅标识目标槽位、接口代号和已等待毫秒数，不能单凭该快照确定服务端根因。旧版报告未记录这些字段，浏览器仍可查看。

## 优先运行本机容器联调

从仓库根目录、安装好项目依赖的 Python 环境运行。需要本机 Linux 容器引擎、Docker Compose v2、uv 与可用的本机 Docker 上下文。首次拉取基础镜像和按锁文件下载 Python 包需要网络。运行阶段使用独立内部网络，没有映射端口、宿主机数据挂载或宿主机 Docker 套接字。测试不会启动既有的 Compose 项目。选择新的报告文件名。

```powershell
docker context show
python -m oncall_ops.sandbox --context desktop-linux --confirm oncall-local --out ../sandbox.json
```

Linux 本机套接字可将 `desktop-linux` 改为对应的本地上下文名，例如 `default`。工具拒绝 TCP、SSH 和远程命名管道。请使用本机默认构建器。镜像按摘要固定，构建目录只包含项目 Python 代码、迁移、测试入口和锁文件导出的依赖。测试消费者没有外部模型和向量库依赖。宿主机不需要 PostgreSQL、平台账号、API Key、生产来源或 kubeconfig。

### 联调如何判定成功

1. 独立 PostgreSQL 应用 Alembic 迁移，RabbitMQ 声明持久化队列。两个 API 的网络命名空间和地址必须不同。测试使用一次性的数据库口令、队列凭据、接收令牌、只读令牌和每实例证书。只在实验内存活，Docker 管理员仍具有容器检查权限。
2. 独立测试服务先应答 200，随后受控返回 503。Prometheus 每秒采集一次服务的 `oncall_sandbox_ready` 指标，连续异常触发告警。Alertmanager 通过 HTTPS 向第一实例投递，启用恢复通知。按[官方接收器配置](https://prometheus.io/docs/alerting/latest/configuration/)生成路由。
3. 执行实际 API 接收、PostgreSQL 事务、Publisher 确认发布及 Celery 领取、租约和报告写入。仅在 [测试进程](../tests/sandbox/runtime.py) 内替换模型执行。替身需观测到 503 与 Prometheus 的 0 才返回证据不足，不推断线上根因。
4. 恢复 HTTP 200 后检查指标回到 1、同一周期关闭、消息只发布一次且只消费一轮。测试身份发布复盘，另一个测试身份标记为演练。核对服务接入验收的完整周期数恰好为 1。测试来源 `staging-local` 不进入生产池。日志主题是隔离占位配置，未连接 CLS。
5. 两个 HTTPS 目标按只读协议做身份核对、正常分流、停止选择首实例、恢复分流。每个正式阶段 10 秒，全局 2 周期/秒。每周期两次请求。仅这一部分是读容量测量。接口首次变为 503 至观察到消费完成、重置服务至收到恢复分别单独计时，含轮询延迟。
6. 退出时清理本次随机项目的容器、网络、卷和应用镜像标签，并重新按项目标签核对。基础镜像和构建缓存可复用。报告只保留随机项目名、计数、运行时间和判定。若清理未确认，先检查报告中的 `project`，用 `docker ps -a`、`docker network ls`、`docker volume ls` 加上 `--filter label=com.docker.compose.project=<本轮项目名>` 逐项核对。只处理属于该次演练的资源，避免全局清理。

### 本地程序联调与多进程压测

这两条命令共用[专用库要求](capacity.md)。将 `DATABASE_URL` 和 `TEST_DATABASE_URL` 从会话安全注入为同一个 `postgresql+asyncpg://…@127.0.0.1:端口/oncall_capacity` 地址，不附加参数。先在空的专用库执行 `alembic upgrade head`。避免和其他压测共用一个库。程序拒绝非专用库和存有业务数据的库，每轮单独创建并清理 schema。

```powershell
python -m oncall_ops.fleet ingress --confirm oncall_capacity --monitoring-bin D:\tools\prometheus-lab --out ../ingress.json
python -m oncall_ops.fleet lab --confirm oncall_capacity --instances 3 --rate 5 --seconds 15 --warmup 3 --workers 8 --p95-ms 500 --out ../base.json
python -m oncall_ops.fleet lab --confirm oncall_capacity --instances 3 --rate 5 --seconds 15 --warmup 3 --workers 8 --p95-ms 500 --baseline ../base.json --out ../repeat.json
```

`ingress` 需在同一受信目录放置 [Prometheus 官方发行版](https://prometheus.io/download/)中的 `prometheus`、`promtool`、`alertmanager` 和 `amtool`。Windows 使用对应的 exe。先核对下载摘要。独立程序先检查配置，再采集回环 API、关闭被测进程、接收告警、重启并检查恢复。触发耗时从进程退出开始，恢复耗时从采集值恢复开始。和容器联调的计时起点不同。

`lab` 每个周期依次在 A 触发、B 重投、A 查询工作台、B 查询详情、A 投递恢复、B 核验恢复。仅剩一个进程时，A 和 B 指同一个进程。各阶段前检查同一控制任务。正式摘流会停止一个自建 API 进程，待它退出后再发压。恢复前以新实例身份重新就绪。每阶段单独核对独立任务、重复通知、恢复、分队列和待发消息。没有按消息积压反推 Worker 能力。

## 授权预生产跨节点只读

该路径默认关闭。本地两类演练与容器结果均不能代替这项验证。真实环境由发布负责人指定只读范围、稳定的参考任务、节点、压测窗口与立即停止条件。客户端不具备部署、删除、重启或修改节点的接口。

1. 按[高可用部署](high-availability.md)配置不可变镜像、实际版本和至少三个可调度故障域。仅在使用 `staging.` 或 `preprod.` 域名的预生产配置里设置 `capacityReadProof: true`。渲染器只给 API 注入 `ONCALL_PROBE_RELEASE` 和由 Downward API 提供的 `ONCALL_PROBE_POD_UID`。移除开关并滚动发布即可关闭身份回执。
2. 将当前 NodeList、PodList 和部署配置保存到受控位置，避免将清单或原始响应提交到仓库。执行原来的离线放置预检和运行时核查。所有组件需满足副本数、镜像和就绪要求。API 数量 2 至 8，逐个对应到不同的就绪主机、不同的 Pod UID 及不同的目标域名，至少覆盖两个故障域。检查依赖清单真实性和新鲜度仍由现场负责人完成。
3. 复制[目标格式](../deploy/ha/fleet.targets.example.json)，替换示例、UTC 时间、所有 API Pod 名和逐实例预生产 DNS 名。时间使用 `YYYY-MM-DDTHH:MM:SSZ`，总窗口最长两小时。选择来自自动告警、已完成且已恢复的稳定控制任务，使用其完整 `diag-` 加 16 位十六进制编号。不得将临时访问凭据写入目标文件。
4. 每个独立 HTTPS 网关只转向指定 Pod，使用系统信任链中的服务器证书，转发时设置 API 已批准的 Host，保留探测头。拒绝部署凭据和其他路径，关闭重定向、缓存和响应压缩。网关必须将专用短期令牌映射到只读服务权限。禁止直接给发压端全局 API Key。客户端发送 `X-Oncall-Probe-Nonce`，逐请求检查 `X-Oncall-Probe-Instance`，用于排查错路由、错误版本和缓存重放。回执摘要不承担鉴权，源站的准入和 TLS 验证仍需独立配置。
5. 通过密钥管理方案注入下表三个变量。先在无凭据的 `GET /live` 对每个实例核对就绪响应、网关标识和实例回执，再携带只读令牌访问 `GET /api/aiops/workspace?limit=1&q=<控制任务>` 及 `GET /api/aiops/jobs?limit=1`。响应上限 128 KiB，不接受跳转、Cookie 重放或环境代理。工作台查询需唯一命中控制任务。服务、告警名、任务标识、诊断轮次、完成与恢复状态及可用时间戳要一致。任务列表只校验读接口基本契约，允许最新记录发生变化。
6. 每阶段前复核参与实例，结束时重新检查全部目标。摘流只调整请求分配。任一请求失败、标识不符、超时、被限流或即将超过授权窗口，停止派发。已在途的调用允许结束。单独观察网关、数据库、生产依赖是否受影响，达到现场中止线时终止 CLI。测试后撤销凭据并关闭专用网关。不要将预生产凭据沿用到生产。

| 环境变量 | 内容 |
| --- | --- |
| `ONCALL_FLEET_ORIGINS` | 用逗号分隔的精确 HTTPS 来源，无路径和端口，必须恰好覆盖目标清单 |
| `ONCALL_FLEET_MARKER` | 网关固定返回的 `X-Oncall-Capacity-Read`，32 至 128 位英数、下划线或连接符，独立于令牌 |
| `ONCALL_FLEET_TOKEN` | 短期专用只读令牌，32 至 512 位 ASCII 英数或 `._~-` |

```powershell
python -m oncall_ops.fleet read --cluster cluster.json --nodes nodes.json --pods pods.json --targets targets.json --confirm-release v5-001 --rate 2 --seconds 12 --warmup 2 --workers 3 --withdraw 1 --min-per-node 10 --out ../read.json
```

以上按两个实例举例。初始及恢复阶段每个实例的计划周期须达到 `--min-per-node`。长期压测、断网、跨区切换和重启需单独授权及评估，不由这个命令执行。

## 容量和基线判读

- 速率单位是每秒全局周期数。每轮在不同实例轮转选择主发端和同伴。以单调时钟调度，迟到超过一个周期或超出并发预算时记录丢弃，不补发突发流量。累计丢弃达到 3 次与阶段计划 10% 向上取整两者的较大值会提前停止。即使未触发提前停止，任一丢弃也会导致阶段未通过。
- 本机 `lab` 每秒 1 至 100 个周期，并发 1 至 32，每阶段 2 至 180 秒，累计不超过 10,000 周期。预生产每秒至多 5 周期、4 并发、每阶段至多 40 秒，含预热的计划总长不超过 120 秒。每次请求另有超时。控制任务与身份核查未计入吞吐和计划时长。
- 正式阶段逐实例、逐接口核查 P95、最少主发周期、请求失败和一致性。P50、P95 和 P99 按实际观测值最近秩计算。小样本 P99 接近最大值。显示的整体 P95 与最慢接口的 P95 不同。预热不设延迟门槛，仍要求没有失败或丢弃。收到停止原因后保留失败报告，未执行阶段不可推算。
- `--baseline` 只接受相同模式、拓扑、负载计划的完整通过记录。比较前重新核对分流、节点样本、控制任务、重启或只读身份、数据库计数和清理状态。环境不同会跳过对照。预生产还比较版本、控制任务和目标清单摘要。差值为本轮减基线，性能回退由发布负责人另行判断。报告用于核对和追踪，来源真实性需在受控存储中另行保证。
- 正常退出码 0 表示本轮在该范围内通过，1 表示未通过或中止，2 表示参数、权限、文件或前置检查错误。文件仅新建。检查 `passed`、`stop_reason`、`cleanup_verified` 和未执行阶段。预生产只读不清理业务数据，清理字段为 null。
