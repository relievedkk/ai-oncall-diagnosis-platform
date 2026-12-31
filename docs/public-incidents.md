# 公开真实事故评测 v1

2026 年 12 月 30 日增加了 [Qwen-Max 优化前后的配对评测](diagnosis-accuracy-2026-12-30.md)。下文保留原有检索和本地小模型成绩。

**建议保持人工复核。** 34 起独立事故中，仅根据用户可见症状和影响范围，历史相似案例检索联合命中 6 起，本地小模型强制选择联合命中 2 起。现有证据不足以支持自动归因或自动处置。该结果衡量给定输入下的分类能力，完整值班 Agent 还会使用时序、日志和变更等上下文，不能直接套用这里的分数。

[第五阶段验收](phase-five.md) · [企业评测流程](field-cases.md) · [数据与出处](../app/evaluation/public_incidents_v1.json) · [已记录的推理结果](../app/evaluation/public_run_v1.json)

## 样本从哪里来

- 从 GitHub 作为服务运营方发布的 30 篇可用性月报中整理 61 起事故，按事故日和事件叙述去重。只采用有明确原因的事件，不使用推测、单纯的状态通报或演练。表中日期链接直达原始月报。2024-04-10 和 2025-04-23 各取当天较早的事件。相同月报列出多起不同事故时，按事故而非文章计数。[2024 年 4 月](https://blog.github.com/news-insights/company-news/github-availability-report-april-2024/) · [2025 年 4 月](https://blog.github.com/news-insights/company-news/github-availability-report-april-2025/)
- 在 **2024-02-20** 按时间划分。27 起历史事故的复盘在该日之前已经发布，最近一篇发布于 2024-02-14。正式评测使用另外 18 篇月报中的 34 起事故，发生日期自 2024-02-26 至 2025-07-28。历史组不进入 34 题分母。
- GitHub 的原始报告给出故障经过和原因。中文摘要、可见症状以及每起事故的一对组件和机理标签由本项目整理，多因素事故压缩到一个主因，存在分类判断误差。来源集中于一个运营方，样本有限且事件之间可能相关。公开资料也可能在模型预训练中出现，不能宣称训练集无重叠。
- 发布口径固定为 `scope=public`、`production_eligible=false`。这些结果无法用于企业生产样本计数、内部质量门槛或灰度授权。企业样本另走[双人复核与批次冻结](field-cases.md)。

## 运行结果

| 方法 | 组件命中 | 机理命中 | 两项同时命中 | 联合命中率的 95% Wilson 区间 | 已作答但未联合命中 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 历史最常见组合 | — | — | 0/34 | 0.00% 至 10.15% | 34/34 |
| 历史相似案例检索 | 10/34 | 8/34 | 6/34（17.65%） | 8.35% 至 33.51% | 28/34 |
| 本地 Qwen2.5 1.5B 强制选择 | 6/34 | 9/34 | 2/34（5.88%） | 1.63% 至 19.09% | 32/34 |

两种逐题方法均完成 34 题，漏交、弃答和运行失败均为 0。相对历史检索，本地模型改对 2 题，同时把另外 6 题改错，两者均错 26 题。模型有 16 次选择“应用服务或计算与任务资源 + 配置错误”，未选过数据库，6 起真实数据库事故均未联合命中。小样本的区间仅描述抽样不确定性，不能据此认定哪类方法普遍更好。

工程上优先增加经授权的指标、变更、队列和依赖证据，允许在证据不足时弃答。方法变更后需要用新的独立样本验证。禁止用本表逐题改写规则，再将同一套题标为新盲测。

### 计分口径

- 问题只含不透明编号、受影响功能 `surfaces`、症状类型 `signals` 和中文现象 `symptom`，另有统一标签表。推理请求不含编号、日期、出处、已确认根因和历史答案。问题文件按编号排序，评分后才按事件日显示。摘要用于核对版本，不代替输入隔离或来源鉴别。
- 固定组合基线选取历史组最频繁的组件与机理组合。检索按影响功能集合、症状类型集合、中文现象相邻字符对的 Jaccard 相似度分别乘 0.5、0.3、0.2 后相加。取最相近的 3 个历史事件，以正相似度对标签组合投票，无正分则弃答。相似度相同按匿名编号排序。检索报告附所用历史案例编号和权重。
- 组件命中、机理命中、联合命中和作答覆盖率均以 34 为分母。错误确诊率为作答但未联合命中数除以作答数，无作答时为空。遗漏、弃答与执行失败分别计数，均不计为命中。每条记录的 `retrieval_exact` 表示历史检索是否联合命中，`vs_retrieval` 是同题对比，顶层 `improved` 和 `regressed` 对应固定组合基线。
- 本地模型输入要求必选一个组合，无法测量主动弃答、证据引用和多轮排障。推理 34 次的单次耗时 P50 为 1,872.877 ms，P95 为 4,331.642 ms。该数据与 API 容量测试相互独立。

## 复验和导入

管理员打开「故障评测 → 公开事故」。浏览器可以查询检索基线、已记录的模型结果、逐题原始出处和差异。打开页面仅重算分数，不会启动推理或向外部模型发送请求。API 参见[接口清单](field-cases.md)。

在仓库根目录执行以下命令。每次使用新的文件名，建议将问题、候选输出与答案放到不同权限域。仅将 `questions.json` 与空白 `template.json` 交给独立执行方。

```powershell
python -m app.evaluation.public_incidents questions --out ../questions.json
python -m app.evaluation.public_incidents template --out ../template.json
python -m app.evaluation.public_incidents reference --out ../reference.json
python -m app.evaluation.public_incidents predictions --out ../retrieval-predictions.json
python -m app.evaluation.public_incidents report --out ../retrieval-report.json
python -m app.evaluation.public_incidents model --out ../model-rescored.json
```

预测文件大小上限为 256 KiB，按 UTF-8 JSON 提交。保留协议、题目摘要和编号，`diagnosed` 必须同时提供标签表中的两个英文标识，`abstained`、`failed`、`missing` 两个标签必须为 null。缺行按漏交统计，禁止重复编号、额外字段和未知标签。应用内上传只做当次比较。命令行返回 0 表示正常执行，3 表示报告有漏交或运行失败，2 表示输入或文件错误。

```powershell
python -m app.evaluation.public_incidents report --candidate ../candidate.json --out ../comparison.json
```

### 重跑本地推理

本次使用 [Qwen2.5-1.5B-Instruct-GGUF](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF) 的 Q4_K_M 量化版本和 [llama.cpp b13802](https://github.com/ggml-org/llama.cpp/releases/tag/b13802)，CPU 3 线程、单请求串行、温度 0、随机种子 42、最大 80 个输出 token。推理工具仅接受固定的公开问题摘要，只访问 127.0.0.1 上的一个模型，不加载企业凭据。模型与运行程序单独准备，仓库仅含结果。不同构建和硬件可能导致输出或耗时不同。[本地服务器参数说明](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)

在独立终端用本机的 GGUF 文件替换示例路径启动服务，在项目环境执行余下两条命令。完成后关闭本次服务。

```powershell
llama-server -m D:\models\qwen2.5-1.5b-instruct-q4_k_m.gguf -t 3 -tb 3 -ngl 0 -c 2048 --parallel 1 --alias qwen2.5-1.5b-instruct-q4_k_m --offline --no-ui --host 127.0.0.1 --port 8081
python -m oncall_ops.public_candidate --questions ../questions.json --model qwen2.5-1.5b-instruct-q4_k_m --port 8081 --out ../model-run
python -m app.evaluation.public_incidents report --candidate ../model-run/predictions.json --out ../model-report.json
```

| 固定项 | 版本或 SHA-256 |
| --- | --- |
| 数据集规范 JSON | `fe6a788c31b6db29b7ec69926de20e225cf0a271904fa637f583feb2660924f3` |
| 问题内容 | `6839a2a29371084611e9f618daa9e171d03ce158c07b21340c2aafe5d60cf48d` |
| 模型仓库修订 | `91cad51170dc346986eccefdc2dd33a9da36ead9` |
| GGUF 文件 | `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e` |
| 本地预测内容 | `d204500c08293b9fa771a25414ce2608e92f5d6a78a9d60cc985be47d0bdcf4a` |

## 正式评测的 34 起事故

点击日期查阅运营方复盘。下列两列结果均以组件和机理同时命中为准。完整的逐题预测标签、编号和耗时可通过上面的 `model` 命令导出。

| 事故日与来源 | 用户可见现象 | 复盘原因摘要 | 本项目分类 | 检索 | Qwen |
| --- | --- | --- | --- | --- | --- |
| [2024-02-26](https://blog.github.com/news-insights/company-news/github-availability-report-february-2024/) | 回调投递、工作流和合并请求界面更新延迟。 | 后台任务队列容量到顶，自动故障切换也未能接管。 | 队列 · 资源耗尽或限流 | 命中 | 未中 |
| [2024-03-11](https://blog.github.com/news-insights/company-news/github-availability-report-march-2024/) | API、代码助手、密钥扫描和移动端二次验证间歇失败。 | 网络配置被发布到错误环境，一处数据中心的回退又被缺失字段阻塞。 | 网络与路由 · 配置错误 | 命中 | 未中 |
| [2024-03-15](https://blog.github.com/news-insights/company-news/github-availability-report-march-2024/) | 云开发环境、自动化和静态站点同时出现错误。 | 权限系统升级框架后发出新语法，生产环境的一部分数据库代理无法解析。 | 身份与授权 · 软件缺陷或不兼容 | 未中 | 未中 |
| [2024-04-05](https://blog.github.com/news-insights/company-news/github-availability-report-april-2024/) | 网页和接口报错增加，大量自动化工作流未能启动。 | 数据库负载均衡变更导致一处数据中心的多个关键数据库连接失效。 | 数据库 · 配置错误 | 未中 | 未中 |
| [2024-04-10](https://blog.github.com/news-insights/company-news/github-availability-report-april-2024/) | 网页编辑文件失败率明显升高，仓库管理、协作和搜索也受影响。 | 当天较早的事件由没有限制范围的查询拖垮主库。 | 数据库 · 查询或事务开销 | 未中 | 未中 |
| [2024-04-11](https://blog.github.com/news-insights/company-news/github-availability-report-april-2024/) | 密码重置和陌生设备验证邮件延迟，部分用户无法及时登录。 | 共享资源池负载升高，另一个后台队列异常阻止邮件队列处理任务。 | 队列 · 资源耗尽或限流 | 命中 | 未中 |
| [2024-05-21](https://blog.github.com/news-insights/company-news/github-availability-report-may-2024/) | 聊天响应变慢，运行器已成功结束但页面状态仍旧，仓库迁移耗时增长。 | 上游操作系统升级后集群内流量分配失衡，引发访问延迟。 | 网络与路由 · 维护或迁移操作 | 未中 | 未中 |
| [2024-06-05](https://blog.github.com/news-insights/company-news/github-availability-report-june-2024/) | 议题时间线上没有显示看板成员变动和状态变更。 | 配置简化中的缺陷使一个后端在轮换后仍使用过期凭据。 | 身份与授权 · 凭据失效或不同步 | 未中 | 命中 |
| [2024-06-27](https://blog.github.com/news-insights/company-news/github-availability-report-june-2024/) | 进行中的迁移全部失败，新任务暂停。 | 迁移所依赖的基础设施凭据失效，需要人工处置。 | 身份与授权 · 凭据失效或不同步 | 命中 | 未中 |
| [2024-07-05](https://blog.github.com/news-insights/company-news/github-availability-report-july-2024/) | 回调投递平均延迟约二十四分钟，部分超过一小时。 | 变更移除了回调后台任务请求中的身份认证，导致任务不能正常提交。 | 队列 · 配置错误 | 未中 | 未中 |
| [2024-07-13](https://blog.github.com/news-insights/company-news/github-availability-report-july-2024/) | 代码补全和对话部分失败，扫描后的自动修复建议缺失或延迟。 | 协作方清理作业错误选中承载关键资源的资源组并移除资源。 | 计算与任务资源 · 维护或迁移操作 | 命中 | 未中 |
| [2024-07-16](https://blog.github.com/news-insights/company-news/github-availability-report-july-2024/) | 代码助手的对话请求几乎全部被拒绝。 | 供应商维护时连接断开，集中重连使下游服务无法承载请求。 | 应用服务 · 外部依赖中断或退化 | 未中 | 未中 |
| [2024-07-18](https://blog.github.com/news-insights/company-news/github-availability-report-july-2024/) | 大量自动化和站点部署任务卡在排队阶段，自托管运行器无法注册。 | 上游网络故障导致区域后端不可达，已有复制策略也未能支持单区失联。 | 网络与路由 · 外部依赖中断或退化 | 未中 | 未中 |
| [2024-08-14](https://blog.github.com/news-insights/company-news/github-availability-report-august-2024/) | 所有用户均无法访问平台的各项服务。 | 错误配置使数据库无法响应路由层健康检查，只读端点因此失联。 | 数据库 · 配置错误 | 未中 | 未中 |
| [2024-09-16](https://blog.github.com/news-insights/company-news/github-availability-report-september-2024/) | 工作流和从源分支进行的站点部署长时间等待。 | 运行器连接管理服务配置错误，进程的 CPU 使用受到限制。 | 计算与任务资源 · 配置错误 | 未中 | 未中 |
| [2024-09-24](https://blog.github.com/news-insights/company-news/github-availability-report-september-2024/) | 云工作空间连接中断，约四分之一的请求失败。 | 发布后外连增加，耗尽了地址转换端口。 | 网络与路由 · 资源耗尽或限流 | 未中 | 命中 |
| [2024-09-30](https://blog.github.com/news-insights/company-news/github-availability-report-september-2024/) | 印度中部无法新建工作空间，已有空间可恢复，其他区域正常。 | 区域存储余量不足，分配缺陷进一步压缩可用空间。 | 存储 · 资源耗尽或限流 | 未中 | 未中 |
| [2024-10-11](https://blog.github.com/news-insights/company-news/github-availability-report-october-2024/) | 代码搜索完全失败，部分补全和自动化运行延迟。 | 数据库迁移后站点 DNS 无法解析，恢复操作又引发级联异常。 | 网络与路由 · 维护或迁移操作 | 未中 | 未中 |
| [2024-11-19](https://blog.github.com/news-insights/company-news/github-availability-report-november-2024/) | 所有用户的站内通知一度停止投递，平均延后约一小时。 | 维护完成后数据库主机仍为只读，阻止通知落库。 | 数据库 · 维护或迁移操作 | 未中 | 未中 |
| [2024-12-17](https://blog.github.com/news-insights/company-news/github-availability-report-december-2024/) | 网页登录、浏览仓库、创建合并请求和评论间歇出错，页面不再自动更新。 | 维护误伤实时更新服务，客户端密集刷新使 Web 服务过载。 | 应用服务 · 资源耗尽或限流 | 未中 | 未中 |
| [2024-12-20](https://blog.github.com/news-insights/company-news/github-availability-report-december-2024/) | 部分营销页面对所有访问者返回 500，其他主要功能可用。 | 提供部分营销页面能力的第三方服务局部中断。 | 应用服务 · 外部依赖中断或退化 | 未中 | 未中 |
| [2025-01-09](https://blog.github.com/news-insights/company-news/github-availability-report-january-2025/) | 多项功能出现 500，波及范围广。 | 发布引入的查询耗尽主数据库资源。 | 数据库 · 查询或事务开销 | 未中 | 未中 |
| [2025-01-13](https://blog.github.com/news-insights/company-news/github-availability-report-january-2025/) | 所有 Git 读写操作均不可用。 | 路由与测试配置变更导致内部负载均衡器丢弃 Git 依赖的跨服务请求。 | 网络与路由 · 配置错误 | 命中 | 未中 |
| [2025-01-30](https://blog.github.com/news-insights/company-news/github-availability-report-january-2025/) | 网页失败率一度超过四成，成功请求平均也要三秒以上。 | 限速所依赖的缓存层硬件故障，缺少自动切换使影响持续。 | 缓存 · 硬件、存储 I/O 或供电 | 未中 | 未中 |
| [2025-02-03](https://blog.github.com/news-insights/company-news/github-availability-report-february-2025/) | 所有用户的迁移请求失败。 | 系统组件部署导致任务所需的容器镜像缺失。 | 计算与任务资源 · 维护或迁移操作 | 未中 | 未中 |
| [2025-03-29](https://blog.github.com/news-insights/company-news/github-availability-report-march-2025/) | 用户不能在网页退订推广邮件，部分订阅确认失败。 | 内部调用凭据过期，监控缺陷使到期前未能提前发现。 | 身份与授权 · 凭据失效或不同步 | 未中 | 未中 |
| [2025-04-11](https://blog.github.com/news-insights/company-news/github-availability-report-april-2025/) | 约四分之三的云工作空间用户无法创建或启动环境。 | 对内部依赖的手动配置调整破坏了工作空间创建和启动流程。 | 应用服务 · 配置错误 | 未中 | 未中 |
| [2025-04-23](https://blog.github.com/news-insights/company-news/github-availability-report-april-2025/) | 多个服务同时出现少量间歇性请求错误，失败率约百分之二至五。 | 当天早间的表结构迁移与查询负载争抢资源，使数据库连接饱和。 | 数据库 · 资源耗尽或限流 | 未中 | 未中 |
| [2025-05-01](https://blog.github.com/news-insights/company-news/github-availability-report-may-2025/) | 议题无法上传附件，受影响的是浏览器上传操作。 | 新功能给客户端请求添加自定义头，触发跨域校验错误。 | 应用服务 · 软件缺陷或不兼容 | 未中 | 未中 |
| [2025-05-28](https://blog.github.com/news-insights/company-news/github-availability-report-may-2025/) | 公开仓库使用指定 Ubuntu 托管运行器的工作流启动变慢。 | 故障切换后后端缓存行为配置错误，影响运行器分配。 | 缓存 · 配置错误 | 未中 | 未中 |
| [2025-05-30](https://blog.github.com/news-insights/company-news/github-availability-report-may-2025/) | 协作软件集成无法处理用户请求或发送通知，但链接预览仍然可用。 | 下游身份提供方的认证异常使集成失去正常访问能力。 | 身份与授权 · 外部依赖中断或退化 | 未中 | 未中 |
| [2025-06-05](https://blog.github.com/news-insights/company-news/github-availability-report-june-2025/) | 大量运行启动延后，另有部分任务间歇失败。 | 服务间流量突增暴露了错误的限流配置，阻塞工作流启动关键路径。 | 应用服务 · 配置错误 | 未中 | 未中 |
| [2025-06-17](https://blog.github.com/news-insights/company-news/github-availability-report-june-2025/) | 已登录用户网页访问异常，部分自动化运行和大文件请求失败。 | 部分网络设备的内部路由策略更新，使数据中心内某些地址段不可达。 | 网络与路由 · 配置错误 | 未中 | 未中 |
| [2025-07-28](https://blog.github.com/news-insights/company-news/github-availability-report-july-2025/) | 企业迁移服务不能处理导入任务，持续数小时。 | 例行改进误停用迁移组件且原配置无法恢复，需要重新供应资源。 | 计算与任务资源 · 维护或迁移操作 | 未中 | 未中 |

## 仅供历史检索的 27 起事故

| 事故日与来源 | 公开日期 | 影响摘要 | 已知原因摘要 |
| --- | --- | --- | --- |
| [2023-01-30](https://blog.github.com/news-insights/company-news/github-availability-report-february-2023/) | 2023-03-01 | 容器仓库返回 500，软件包请求和站点构建大面积失败。 | 容器仓库启用 Redis 认证后，部署文件中固定的连接配置未能提供正确身份。 |
| [2023-02-07](https://blog.github.com/news-insights/company-news/github-availability-report-february-2023/) | 2023-03-01 | 东南亚工作空间无法创建、启动或连接，其他地区正常。 | 云供应商承载该区工作空间的数据中心中断。 |
| [2023-02-28](https://blog.github.com/news-insights/company-news/github-availability-report-march-2023/) | 2023-04-05 | 美国东部工作空间的创建与启动失败增多。 | 供应商分配虚拟机变慢，拖延了工作空间的启动。 |
| [2023-03-01](https://blog.github.com/news-insights/company-news/github-availability-report-march-2023/) | 2023-04-05 | 多个软件包仓库同时响应变慢，出现间歇性 5xx。 | 承载 MySQL 的虚拟机节点磁盘异常，连接与查询同时受影响。 |
| [2023-03-02](https://blog.github.com/news-insights/company-news/github-availability-report-march-2023/) | 2023-04-05 | 自动化工作流请求频繁失败，并出现 TLS 校验异常。 | CDN 供应商变更配置，给部分生产地址绑定了错误证书。 |
| [2023-03-15](https://blog.github.com/news-insights/company-news/github-availability-report-march-2023/) | 2023-04-05 | 容器、NPM、NuGet 和 RubyGems 仓库同时延迟升高。 | 维护主库时，未排空的长查询引发阻塞。 |
| [2023-03-27](https://blog.github.com/news-insights/company-news/github-availability-report-april-2023/) | 2023-05-03 | 代码托管、协作、接口和自动化等多项功能同时退化。 | 高频查询变更增加了锁竞争，持续耗尽资源，后续切换未能自动完成。 |
| [2023-03-29](https://blog.github.com/news-insights/company-news/github-availability-report-april-2023/) | 2023-05-03 | 工作流无法推进，短暂好转后再次停滞。 | 后台任务增加读写竞争，数据库代理层的事务池和查询资源耗尽。 |
| [2023-03-31](https://blog.github.com/news-insights/company-news/github-availability-report-april-2023/) | 2023-05-03 | 部分仓库管理员打开合并请求文件页时持续收到 500。 | 功能推广通知的过期时间配置错误，页面代码仍引用已失效的常量。 |
| [2023-04-18](https://blog.github.com/news-insights/company-news/github-availability-report-april-2023/) | 2023-05-03 | 访问议题和合并请求时持续返回 5xx。 | 数据库基础设施滚动变更误删仍在接收请求的节点。 |
| [2023-05-09](https://blog.github.com/news-insights/company-news/github-availability-report-may-2023/) | 2023-06-14 | 代码读写失败，自动化、回调、协作和接口一起受影响。 | 所用数据库版本存在崩溃缺陷，该集群的特殊配置使问题更易触发。 |
| [2023-05-10](https://blog.github.com/news-insights/company-news/github-availability-report-may-2023/) | 2023-06-14 | 应用令牌签发失败，多个依赖授权的接口与工作流不可用。 | 新请求触发代价高的权限数据写事务，反复超时。 |
| [2023-05-16](https://blog.github.com/news-insights/company-news/github-availability-report-may-2023/) | 2023-06-14 | 议题、合并请求及代码操作不可用，其余多项功能部分失败。 | 键值数据主库硬件崩溃，自动选主因丢失数据的风险中止。 |
| [2023-06-07](https://blog.github.com/news-insights/company-news/github-availability-report-june-2023/) | 2023-07-12 | 推送代码后自动化与回调延迟，最长接近一小时。 | 单个仓库密集推送使任务访问 Git 后端时被限速，积压蔓延至后台队列。 |
| [2023-07-21](https://blog.github.com/news-insights/company-news/github-availability-report-july-2023/) | 2023-08-09 | 多项服务同时部分不可用，请求改道后用户影响减轻。 | 一个数据中心部分断电，导致计算能力骤减。 |
| [2023-08-15](https://blog.github.com/news-insights/company-news/github-availability-report-august-2023/) | 2023-09-13 | 回调投递持续变慢，最长延迟超过四小时。 | 投递量持续飙升，超过回调队列的消化能力。 |
| [2023-08-29](https://blog.github.com/news-insights/company-news/github-availability-report-august-2023/) | 2023-09-13 | 回调和自动化等异步任务普遍延后。 | CPU 限速叠加过短的消费者会话超时，Kafka 消费者反复重组，分发停滞。 |
| [2023-09-05](https://blog.github.com/news-insights/company-news/github-availability-report-september-2023/) | 2023-10-11 | 大量面向用户的服务同时不可用或性能退化。 | 共享数据主机的底层文件系统写入出错，导致主库不可用。 |
| [2023-09-19](https://blog.github.com/news-insights/company-news/github-availability-report-september-2023/) | 2023-10-11 | 项目看板中绝大部分数据无法访问。 | 主数据存储迁移时索引约束配错，破坏了项目数据的可用性。 |
| [2023-10-17](https://blog.github.com/news-insights/company-news/github-availability-report-october-2023/) | 2023-11-13 | 约三分之二的开发环境用户创建或启动工作空间失败。 | 增加新区域带来额外认证请求，全局第三方依赖对区域认证层限流。 |
| [2023-10-25](https://blog.github.com/news-insights/company-news/github-availability-report-october-2023/) | 2023-11-13 | 多个区域间歇出现代码补全请求失败。 | 自动流程升级承载补全模型的节点，部分区域服务中断。 |
| [2023-11-03](https://blog.github.com/news-insights/company-news/github-availability-report-november-2023/) | 2023-12-13 | 网页和 API 大量返回 404 或其他错误，授权请求失败。 | 授权服务的优化引入内存泄漏，在高负载下暴露。 |
| [2023-12-27](https://blog.github.com/news-insights/company-news/github-availability-report-december-2023/) | 2024-01-17 | 工作空间创建全部失败，部分旧环境也无法恢复。 | 轮换密钥回退时禁用旧密钥，暴露了服务间读取密钥的缺陷。 |
| [2023-12-28](https://blog.github.com/news-insights/company-news/github-availability-report-december-2023/) | 2024-01-17 | 部分持续集成和代码片段相关的通知邮件没有发出。 | 轮换后部分 SMTP 服务未获得新凭据，后端投递认证失败。 |
| [2023-12-29](https://blog.github.com/news-insights/company-news/github-availability-report-december-2023/) | 2024-01-17 | 注册和新登录失败，已有会话仍可使用。 | 凭据轮换没有同步到前端缓存，未登录访问路径出现身份不匹配。 |
| [2024-01-09](https://blog.github.com/news-insights/company-news/github-availability-report-january-2024/) | 2024-02-14 | 单个站点建立连接变慢，Git 等服务出现超时或 5xx。 | 主机滚动升级期间可用容量减少，过低的并发连接上限阻塞了请求。 |
| [2024-01-31](https://blog.github.com/news-insights/company-news/github-availability-report-january-2024/) | 2024-02-14 | 部分启用了 IP 允许列表的客户无法从原先放行的地址访问。 | 部分边缘负载均衡器把 IPv4 地址改为映射格式，允许列表没有正确识别。 |
