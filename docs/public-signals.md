# 用公开数据回放监控、日志、云服务事件和电商请求

这套检查用于发现监控数据被误读、日志被过度解释、告警周期串单等问题。管理员进入「故障评测 → 数据回放」即可切换序列、核对日志筛选和查看事件恢复记录。页面读取[监控、日志与事件汇总](../static/public-signals-v1.json)、[队列演练记录](../static/public-delivery-v1.json)和[电商流量汇总](../static/public-http-v1.json)，无需运行模型或下载原始数据。可直接进入 `/#field/signals/http` 查看 HTTP 请求，或进入 `/#field/signals/events` 查看队列中断演练。

## 来源与用途限制

| 公开来源 | 实际使用的数据 | 使用边界 |
| --- | --- | --- |
| [NAB 的 AWS 监控数据](https://github.com/numenta/NAB/blob/master/data/README.md)及[异常窗口](https://github.com/numenta/NAB/blob/master/labels/combined_windows.json) | `realAWSCloudwatch` 下 17 条真实序列，含 CPU、网络、磁盘等指标 | 只把 10 条 CPU 序列映射为服务 CPU 读数。其他序列仅比较相对变化。下载时保留 [NAB 许可](https://github.com/numenta/NAB/blob/master/LICENSE.txt) |
| [Loghub 的 BGL 日志](https://github.com/logpai/loghub/blob/master/BGL/README.md) | Blue Gene/L 超级计算机 2,000 行样本及原始告警标记 | [Loghub 许可](https://github.com/logpai/loghub/blob/master/LICENSE)列明研究或学术用途。使用前核对授权，企业产品不要随包分发原始日志 |
| [Zenodo 电商 HTTP 日志](https://zenodo.org/records/18895701) | 178,939 次真实请求，覆盖连续 24 小时 | © 2026 Grzegorz Chodak，[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。保留每分钟的状态码计数，原始请求不进入版本控制、发布包或模型 |
| [Google Cloud 服务事件历史](https://status.cloud.google.com/incidents.json)及[字段定义](https://status.cloud.google.com/incidents.schema.json) | 本次快照含 8 起已恢复事件，起始日期覆盖 2026-02-27 至 2026-10-20 | 仅取开始和恢复时刻、严重度与关联产品，用摘要代替原始 ID。原始说明留在本地下载目录，不进入告警、报告或模型 |

Loghub 数据来源见 [Loghub 仓库](https://github.com/logpai/loghub)，引用 Jieming Zhu、Shilin He、Pinjia He、Jinyang Liu、Michael R. Lyu 的《Loghub: A Large Collection of System Log Datasets for AI-driven Log Analytics》，ISSRE 2023。BGL 研究背景见 Adam Oliner 和 Jon Stearley 的《What Supercomputers Say: A Study of Five System Logs》，DSN 2007。

[NAB 与 Loghub 版本清单](../app/evaluation/public_signal_sources_v1.json)固定提交版本和各文件摘要。云事件接口会滚动更新，项目保留[最小化事件快照](../app/evaluation/public_signal_history_v1.json)。原始数据下载至被 Git 忽略的 `.runtime/public-signals-v1/`。不要将该目录挂载为静态文件目录、知识库或模型上下文。

## 复现同一批结果

只需一项可以离线运行的真实数据测试时，执行 `python -m app.evaluation.public_http`，无需下载研究用途的日志。详见[电商 HTTP 请求与可用性](#电商-http-请求与可用性)。下列命令用于复验另外三类数据。

在项目根目录激活已安装项目依赖的 Python 环境。下载步骤只访问固定版本的公共仓库。使用 `--frozen-history` 时无需访问 Google Cloud。下载器不使用本机代理凭据，不跟随重定向。

```powershell
python -m app.evaluation.public_signals fetch --frozen-history
python -m app.evaluation.public_signals run --frozen-history --verify static/public-signals-v1.json
python -m app.evaluation.public_signals run --frozen-history --report .runtime/public-signals-v1/recheck.json
```

- `run` 始终离线。它验证本地输入，使用内存诊断仓库，检查待投递记录，不连接业务数据库、模型、消息代理或处置控制端。
- 退出码 `0` 表示功能检查通过，指定 `--verify` 时还要求完整报告一致。`1` 表示报告不一致或检查未通过。`2` 表示参数、文件或数据源异常。摘要有差异时保留原文件，先检查版本与输入，再检查算法。
- 页面点击「比对本地报告」，选择 `recheck.json`。文件在浏览器中解析，限制 512 KiB，不上传。通过本机地址或 HTTPS 打开页面以使用摘要校验。摘要可检查内容变化，不能证明作者身份。
- 如默认缓存缺失、损坏或被手动修改，用两个命令相同的 `--cache .runtime/signals-check-02` 指定新的空目录。禁止把输出指向业务配置。基准报告不会被 `--verify` 覆盖。

## 更新云事件样本

将新旧快照分目录保存，方便回溯。以下命令先下载三类来源，再使用缓存内的云服务历史生成新报告。

```powershell
python -m app.evaluation.public_signals fetch --cache .runtime/signals-latest
python -m app.evaluation.public_signals run --cache .runtime/signals-latest --report .runtime/signals-latest/report.json
```

重复 `fetch` 会复用缓存。明确要更新该目录的滚动事件时加 `--refresh-history`。更新前验证返回数据，通过后原子替换。未恢复事件单独计数且不参与恢复测试。事件 ID 重复、时间反转、产品缺失或无法识别的级别会中止本次回放。数据源摘要不同会提示版本变化，避免把不同样本的差异当作回归。

## 本次测量

### 监控时序

17 条原始序列共有 67,740 个点，重复时间戳产生了 22 条多余记录，1 个时刻存在冲突值，相邻唯一时刻中有 19 个间隔偏离 5 分钟。重复时刻不参与变化比较，不规则间隔会重置比较窗口。10 条 CPU 序列中的 40,320 个点通过看板实际聚合函数逐点核对。共检查 1,318 个时间窗，8 个缺失位置保留为缺样。

变化比较只使用当前与之前的数据，先独立产生提示，再与标签窗口比对。基线固定为前 24 个点的中位数，比较末点或最近 3 点的中位数，绝对相对变化达到 50% 记一次提示。需要 27 个连续有效点且基线非零。共 58,506 个可比较点，30 个标注窗口中有 29 个具备可比较点。

| 比较方式 | 至少提示一次的标注窗口 | 窗口外提示点 / 可比较点 |
| --- | ---: | ---: |
| 末点 | 22 / 30 | 7,804 / 52,963（14.7%） |
| 最近 3 点中位数 | 19 / 30 | 4,958 / 52,963（9.4%） |

平滑后窗口外提示减少，同时少覆盖 3 个标注窗口。短时尖峰仍需要查看原始曲线和已有告警规则。这里按采样点和窗口分别计数，不能解读为故障误报率、根因准确率或官方 NAB 成绩。系统只展示相对变化，不把 50% 试验阈值写进生产告警规则。[看板和巡检口径](observability.md#巡检与诊断如何使用这些数据)允许在较短的窗口中使用至少 12 个基线点。

### 在真实 Prometheus 上复验

本次还用独立的 Prometheus 把上述 40,320 个 CPU 点写入临时时序库。看板实际查询了 1,318 个窗口，监控工具另查 58 个区间。两条路径读回的值和对应时间戳与源数据逐点相符，8 个缺失位置均未被补零。每个缺失时刻还单独作为一次查询的结束时间，确认界面与工具都能识别末点缺失。原记录未标明时区，本测试统一按 UTC 解释，不平移到当前时间。

确认已准备好上文的离线缓存和本地 Docker。第一次需要拉取与 [监控镜像](../monitoring/Dockerfile) 一致的基础镜像。测试本身禁止自动拉取，使用随机回环端口、空采集配置和临时数据卷。

```powershell
docker image pull prom/prometheus@sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0
$env:ONCALL_PUBLIC_SIGNAL_CACHE = '.runtime/public-signals-v1'
$env:ONCALL_DOCKER_TESTS = '1'
python -m pytest -q tests/test_public_signal_prometheus.py
```

测试用 [promtool 的 OpenMetrics 回填](https://prometheus.io/docs/prometheus/latest/storage/#backfilling-from-openmetrics-format) 创建独立数据块。严禁指向业务 Prometheus 或复用其数据卷。查询通过 `sum by (environment)` 保留 `environment="public-replay"`，避免聚合后丢失演练标记。系统会拒绝将这些数据作为生产处置证据。若其他查询丢弃标签，单靠返回值无法恢复来源，应保持采集及存储隔离。

[Prometheus 的回看机制](https://prometheus.io/docs/prometheus/latest/querying/basics/#staleness)可能让短暂缺样返回上一个值。实测结论限定在这套 5 分钟采样、固定镜像和查询配置。接入实际服务时，应结合采集频率、回看时长及抓取状态检查数据新鲜度。

### 电商 HTTP 请求与可用性

[Grzegorz Chodak 发布的电商访问日志](https://zenodo.org/records/18895701)含 178,939 次真实 HTTP 请求。原作 *Online Shop Server Logs for Bot Traffic and Web Usage Analysis (Dec 2025) Anonymized*，© 2026 Grzegorz Chodak，[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。[原始记录 DOI](https://doi.org/10.5281/zenodo.18895701) 对应 v1。项目仅提取时间和状态码，发布[分钟统计](../app/evaluation/public_http_minutes_v1.json)与[小时和全天汇总](../static/public-http-v1.json)。原作者未参与本系统评测。

时间范围从 2025-12-07 00:00:03 至 12-08 00:00:02，包含首尾两秒，均使用源记录的 UTC+1。以首条记录为起点每 60 秒分桶，得到 1,440 分钟、10 种状态码。最少每分钟 8 次，最多 589 次。高峰在 21:00:03 至 22:00:02，共 14,011 次。重复访问作为各自的请求保留。

| 分类 | 请求数 | 解释 |
| --- | ---: | --- |
| 2xx | 121,694 | 占 68.01% |
| 3xx | 7,088 | 按原状态码统计 |
| 4xx | 50,157 | 占 28.03%，其中 444 有 47,588 次，499 有 368 次，其余 2,201 次 |
| 1xx 及 5xx | 0 | 没有观察到这些状态码。不能据此判定所有请求都成功 |

在「故障评测 → 数据回放 → HTTP 请求」可查看全天或单小时、定位高峰、导出或比对独立报告。默认非 5xx 占比为 100%。勾选「将 444、499 也算作失败」后，试算结果为 (178,939 − 47,588 − 368) / 178,939 ≈ **73.20%**。这只是一种假设，不表示真实客户成功率。试算不会写入服务配置或更改生产预算。

[NGINX 对 444 的说明](https://nginx.org/en/docs/http/ngx_http_rewrite_module.html#return)及[499 在源代码中的定义](https://github.com/nginx/nginx/blob/master/src/http/ngx_http_request.h)可作为排查线索。该数据集不足以确认网关策略、请求意图和业务结果。不要把全部 4xx、连接中断或拦截请求都认定为故障。

命令从项目根运行，默认使用内置分钟计数，独立于 NAB 和 Loghub 缓存。最后一条命令按需联网，从固定 Zenodo 文件重新下载并核对 SHA-256、记录数与每格计数。原始内容只在内存中处理，脚本不写入客户端标识、路径、来源页或请求头。导出时选择尚不存在的 JSON 文件。

```powershell
python -m app.evaluation.public_http
python -m app.evaluation.public_http --report .runtime/public-signals-v1/http-recheck.json
python -m app.evaluation.public_http --check-source --verify static/public-http-v1.json
```

在准备好上文的 Prometheus 镜像后，只验证这一类数据可运行以下用例。它把 14,400 个桶值转换为累计计数器，额外生成一个零基线，沿用事件时间。测试传输层只把即时查询的评估时钟设为窗口末端。真实 PromQL、代码中的聚合、看板与助手共用的统计口径均保留。

```powershell
$env:ONCALL_DOCKER_TESTS = '1'
python -m pytest -q tests/test_public_signal_prometheus.py::test_real_http_availability_and_monitoring_are_isolated
```

从临时时序库读回的 14,400 个增量与输入完全相符。服务目标查询核对全天分类，助手查询最后 31 个时刻的请求速率和 5xx 错误率。没有 5xx 序列但有正常流量时，错误率为零。另建独立的对照服务混入两类来源，确认返回 `mixed_sources` 且不产生预算。真实业务中的 [increase 会外推到查询区间边界](https://prometheus.io/docs/prometheus/latest/querying/functions/#increase)，计数可能为小数。这里使用已知起始值和对齐的采样时间，不能推断线上同样没有采集误差。

### 系统日志

将原始严重度和消息映射到单个测试服务，先执行项目的日志筛选与分组。首列真实标签始终从筛选输入中剥离，仅在最后核对。388 行符合严重度条件，其中 143 行有告警标签，245 行标记为非告警。结果分为 127 组，最大一组 60 行。重复仍保留在计数中。严重度不能单独证明故障，组数也不能代表独立事故数。

### 云服务事件与告警周期

8 起事件涉及 54 个不同产品。按受影响产品拆分得到 93 个周期。通过项目的 Alertmanager 数据模型和告警服务，每个周期依次模拟触发、等价时间格式重投、恢复、重复恢复和迟到触发，共 465 条投影记录。先打开所有周期再从旧到新恢复，检查同一产品多次故障能否隔离。

93 个周期均复用了原任务，正确匹配恢复时间，并且每周期只有一条待投递记录，队列选择均符合严重度映射。迟到通知没有重新打开已恢复任务。5 次通知的顺序为本地构造，公开事件只提供真实边界和产品范围。这里验证的是入库、去重和路由，未测量代理实际送达或模型推理。

### 隔离队列演练

“云服务事件”里的“查看队列中断与乱序恢复演练”读取[单独的演练记录](../static/public-delivery-v1.json)。浏览器会核对所用云事件快照、两类队列的任务数和投递次数。在支持 Web Crypto 的环境中还会校验内容摘要。可以导出这份记录。页面不会连接 RabbitMQ、发起诊断或上传文件。

这次演练使用 FastAPI 鉴权路由、独立 PostgreSQL 和 RabbitMQ、项目的 Outbox 发布逻辑与 Celery 单线程 Worker。实际执行了任务领取、状态落库、报告保存以及父子追踪标识核对。模型工作流替换成固定的标识回显，用来验证每份报告能回到正确的任务。

1. 每隔一起事件让恢复通知先于触发送达。93 个周期中有 33 个先收到恢复，60 个先触发。每周期仍投递 5 次，合计 465 条。两类顺序的任务都正确保留恢复时间。另一次把所有周期都反序，修复前有 93 个周期误显示为未恢复，修复后为 0 个。
2. 一名发布者领取 20 条记录。在第一条消息收到 RabbitMQ 确认、数据库还没写回成功时，测试在该位置抛出中断信号。其余发布者不能抢占有效租约。测试只在隔离库中把这批锁的时间提前 6 分钟，再由两名发布者并发重新领取，校验过期持有者不能回写。
3. 严重队列 27 个任务，默认队列 66 个。Worker 收到 94 次投递，识别出 1 次已完成任务。每个周期只执行 1 次，持久化报告 93 份，最终四条业务队列待取数均为 0。模型调用数为 0。验证范围不含线上故障率、模型判断、机器断电或跨主机容灾。

在本地 Docker 准备好 `postgres:16.4-alpine`、`ai-oncall-rabbitmq:4.1-hardened` 两个镜像后，单独运行以下测试。它在回环地址分配随机端口，新建独立容器，测试完成后检查清理结果。测试子进程在临时目录运行，不复用部署配置或业务队列。它先核对回环地址、测试库身份和空库状态，再用正式迁移脚本执行 `alembic upgrade head` 和 `alembic check`。如果数据库已有业务表，演练拒绝继续。要排查告警恢复和处置竞态，另按[测试库要求](development.md#postgresql-集成测试)运行 `tests/test_alert_ordering.py`。

```powershell
$env:ONCALL_DOCKER_TESTS = '1'
python -m pytest -q -s tests/test_public_signal_delivery.py
```

### 根因证据包

另对 [RCAEval 受控实验数据](https://github.com/phamquiluan/RCAEval)执行全量离线预检，逐例对照开发审计和 54 份证据包。合计 8,673,855 条原始日志，3,639,962 条进入可见窗口并被处理。同一案例的多个时间窗复用解析结果后，三次复验的证据内容均与首轮一致，首轮耗时 52 分 14 秒，优化后三次复验的中位数为 34 分 45 秒。并行负载和代码有变化，测量仅供本机参考。开发审计未通过付费门槛。见[执行方法、耗时与限制](rcaeval-v51-full-evaluation.md#2026-12-30-本机离线一致性复验)。

### 发布与回退检查

2026-12-30 在本地用同一套代码制作独立发布包，执行 `uv sync --frozen --no-dev`。发布目录没有部署凭据、研究数据缓存和原始访问日志。该包在 Windows 端复现两份公开回放报告。Linux Worker 在只读、禁网、UID 10001 的容器内复现电商报告，服务目录摘要与发布清单相同。对照发布包与本地页面返回的三份报告和四个脚本或样式文件，七份内容逐字节一致。

在另一组一次性 PostgreSQL 和 RabbitMQ 实例中，用发布包的解释器和代码重做队列演练。对已完成的 93 个周期，将数据库从 `20261230_0017` 回退到 `20261229_0016`，再升级至 `20261230_0017`。各阶段分别读取任务、报告和投递表的全部字段并排序比对，三张表各 93 条，内容均未变化。最后一次 `alembic check` 通过。

刻意放入的一条待匹配恢复记录随降级被移除。重新升级后表与过期时间索引均存在，表为空。实际维护前先暂停新通知，核实未匹配恢复和迟到触发，再按[升级及回退步骤](diagnosis-recovery.md#部署顺序)操作。这项演练只在一次性测试库执行，不能保证业务数据在其他版本间可以无损回退。

### 在本机复验登录和队列状态

[发布联调测试](../tests/test_public_signal_release.py)从当前代码和示例服务目录打包，在新的虚拟环境中离线安装正式依赖。它用本机 Docker 启动单独的 PostgreSQL、RabbitMQ、etcd、MinIO 和 Milvus。运行前准备好当前平台的 uv 依赖缓存，并在本机备齐测试文件 `IMAGES` 中固定的五个镜像。RabbitMQ 使用项目构建的加固镜像。测试不会在线拉取镜像或下载研究日志。

在已激活开发虚拟环境的项目根目录中执行以下命令。测试结束时恢复原来的环境变量。

```powershell
$previous = $env:ONCALL_DOCKER_TESTS
try {
    $env:ONCALL_DOCKER_TESTS = '1'
    python -m pytest -q --no-cov tests/test_public_signal_release.py
} finally {
    $env:ONCALL_DOCKER_TESTS = $previous
}
```

1. 启动隔离组件，生成一次性凭据。服务端口只绑定回环地址，未登录请求不能读取诊断工作区和就绪详情。
2. 通过正式迁移和队列处理 465 条模拟通知，校验 93 份报告与已发布的演练汇总对应。诊断正文由固定流程生成，不使用模型。
3. 通过实际 HTTP 端口访问 Uvicorn。没有消费者时，`/live` 返回 200，带认证的 `/ready` 返回 503。两条诊断队列都有消费者后，`/ready` 返回 200。停止测试 Worker 后回到 503，`/live` 仍返回 200。
4. 使用测试管理员登录，核对三份静态报告、已恢复筛选和三页任务 ID，抽查首、中、末三份报告的正文、执行轨迹、交接记录和服务目标接口。退出后再次访问工作区应返回 401。
5. 校验打包文件未变。只清理由本轮标记且身份相符的容器、卷和网络，并再次检查没有残留。本机演练还验证了应用输出不含本次生成的管理员密码、API 密钥、Webhook 令牌和数据库、消息队列密码。

### 界面检查

使用公开访问日志的整日统计验证「服务目标」中的非 5xx 占比、4xx 数量和演练标记。来源混杂、缺样或请求失败时清除上次的预算，查询失败后可以重试。数据回放页检查了明暗两套配色、键盘切换时段和窄屏显示。在 320 和 375 像素宽度下，四个摘要指标分成两行。按主要文字与背景配色计算，抽查组合中最低文字对比度为 5.75∶1，最低图表色块对比度为 4.14∶1。以上仅覆盖本页抽查的视图和状态。

### 其他运行检查

- [独立 HTTP 探针](windows-operations.md)保留 HTTPS 证书校验，本机 HTTP 不加载证书库或读取系统代理。在 Windows 上用相同的 300 毫秒慢响应端点、50 毫秒套接字超时各执行 48 次。修改前后均识别为超时，包含状态落盘的单次中位数从 135 毫秒降至 78 毫秒。负载和调度存在差异，结果仅作本机对照。
- [冷备恢复演练](windows-operations.md)使用独立的合成数据。复查 PostgreSQL 表、RabbitMQ 持久队列、Milvus 向量样本和上传文件，验证源端重启、目标端恢复与资源清理。第二轮约 123 秒，清理失败数为 0。这里的合成库与发布联调用的 93 个告警周期属于不同测试，不能据此推算业务库的恢复时长。
- 生产侧仍需用实际服务和流量复核监控查询及告警策略。定制 PromQL 若在上游提前聚合并丢弃来源标签，下游无法恢复来源信息。回放应使用独立采集实例，避免把研究数据与业务时序写进同一个时间序列。

## 2026-12-30 本地验收记录

| 验证范围 | 实测结果 |
| --- | --- |
| Windows 全量回归 | 使用独立 PostgreSQL 测试库、临时 Milvus 集合及校验过的公开缓存，2,107 项通过，9 项按条件跳过。`app` 行覆盖率 84.98%。迁移后和用例结束时的结构检查均通过，临时测试库已移除 |
| Linux 权限 | 在与发布包配套的 Worker 镜像中补跑 3 项 Windows 未能执行的测试，覆盖本机配置文件权限、发布包符号链接和恢复目录符号链接 |
| Docker 联调 | 另跑 6 项，涵盖真实 Prometheus 的两组回放、队列重投、完整发布联调、冷备恢复和非 root 共享日志读写。全部通过 |
| 前端 | 76 项 Node 测试全部通过，包括整日 HTTP 统计、演练与业务区分、清除旧预算和监控请求重试 |
| 构建与质量 | 锁文件离线检查、两份 Compose 配置检查、Prometheus 规则单测、Ruff 项目检查及变更文件检查通过。Bandit 在 `app` 与 `mcp_servers` 未报告问题 |

以上为同一版代码的分组验证，单独补跑的 9 项与全量回归中的 9 个跳过项一一对应。重复检查未累加。24 条弃用提示来自 PyMilvus 与 SQLAlchemy。项目已限制 PyMilvus 版本，旧集合接口仍需迁移，详见[开发与测试说明](development.md#启动方式)。这些测试不衡量企业故障根因识别率、跨地域切换或生产容量。

## 开发回归

```powershell
python -m pytest -q tests/test_public_signals.py tests/test_public_http.py tests/test_signal_quality.py tests/test_signal_provenance.py tests/test_alert_ordering.py -m 'not integration'
node --test tests/public_signals.test.cjs tests/reliability_http.test.cjs
```

以上测试使用内置样本、固定历史和模拟传输，不依赖公共网站。若已按用途限制准备好下载缓存，还可以在本地验证服务接口。

```powershell
$env:ONCALL_PUBLIC_SIGNAL_CACHE = '.runtime/public-signals-v1'
python -m pytest -q tests/test_public_signal_adapters.py
```

- 在进程内调用 FastAPI 告警路由，先检查缺少认证的请求会被拒绝，再并发重投触发与恢复。93 个周期各保留一条待投递记录。
- 用固定历史和缓存重新计算完整报告，逐字段核对公开数据汇总及其摘要。
- 临时 HTTP 服务只监听 `127.0.0.1` 的随机端口，按 Prometheus 的返回格式输出真实 CPU 点。10 条序列的末段和 8 个缺样位置共 18 个时间窗经看板及 FastMCP 工具分别读取，逐点核对数据和状态。
- 用进程内的 FastMCP 服务模拟 CLS SearchLog。388 条严重度匹配的真实日志分 21 页送入 LangChain 工具，每页混入一条其他服务的对照记录。验证目标记录无遗漏、无重复，其他服务的消息未泄露。测试不访问真实云账号。

不设置缓存变量时，读取外部研究缓存的三项测试跳过。若要确认 PostgreSQL 行为，按[测试数据库说明](development.md#postgresql-集成测试)准备独立的 `TEST_DATABASE_URL`，再执行 `python -m pytest -q tests/test_public_signal_postgres.py`。该用例在单独的事务与随机 schema 中运行，结束时检查回滚结果。不要把集成测试连接到业务库。

在一次性终端中启用 `ONCALL_DOCKER_TESTS`，仅运行列出的独立用例。测试结束后关闭该终端，或恢复这两个测试变量的原值。Docker 测试使用单独的实例，不复用已启动的应用容器。

所有结果固定为 `scope=public` 和 `production_eligible=false`。公开事件没有提供与本项目一一对应的内部根因真值，不能加入企业验收分母。根因评测另见[运营方公开复盘](public-incidents.md)和[自有事故独立复核](field-cases.md)。
