# 真实业务来源接入

## 1. 确定授权和环境

由服务负责人提供服务标识、告警规则名、监控作业、责任人、日志主题、手册与目标。按[示例服务目录](../config/service_catalog.example.json)登记。确保授权的团队能查阅这些服务。目录中的指标、地域、日志主题和服务目标应经过数据所有者检查，预检只核对配置和映射，无法证明有实时指标或权限。

将[示例来源文件](../config/business_sources.example.json)复制到部署配置目录，设置 API 进程 `BUSINESS_SOURCES_PATH` 指向该文件。相对路径按 `ONCALL_CONFIG_ROOT` 或工作目录解析。此项默认留空，未配置时专用入口拒绝投递。原 `/api/alerts/webhook` 继续使用独立凭据，历史及旧入口任务的来源字段为空，不会自动进入生产评测。

```json
{
  "sources": {
    "staging-commerce": {
      "environment": "staging",
      "mode": "shadow",
      "services": ["checkout", "orders"],
      "token_files": ["/run/secrets/oncall-commerce-staging"]
    }
  }
}
```

- 来源标识以 `production-` 或 `staging-` 开头，必须与环境一致。后缀由 1 至 52 个小写字母、数字或短横线组成，首字符为字母或数字。每个来源使用独立的名称和凭据。生产与预生产分别配置，禁止将同一来源名分配给不同组织。
- 每个接收器最多允许 100 个服务，填写服务目录的规范标识。规则来自目录 `alert_rules`，采用精确匹配。正式投递还需配置负责人、指标和手册。平台自身故障、队列积压和处置告警走运维通知路由，避免由本平台再次诊断。
- 生产与预生产应使用各自的部署、监控和存储。仅靠环境字段无法实现物理隔离。新来源的预生产任务不能获得真实扩容授权。生产来源身份表示管理员已登记并授权的发送方，不能单独证明告警对应真实故障。
- 密钥文件由部署平台只读挂载到 API 实例。使用绝对路径，Windows 路径可写成 `D:/oncall-secrets/commerce.token`。每个文件一行，使用凭据管理系统生成的独立随机值，32 至 4096 个 ASCII 字符，允许字母、数字及 `._~+/=-`。请勿将文件放进仓库、静态资源目录、上传区、容器镜像或知识索引范围。API 与旧告警凭据不能复用。
- 生产仅允许获准的发送方通过受保护的 HTTPS 网关访问对应的 POST 路径。限制入口速率、请求体、出口权限与凭据文件访问。禁止代理记录 Authorization 和原始请求正文。保留旧服务与运维路由的独立访问控制。

## 2. 上线前预检

使用[多实例模板](high-availability.md)时，在集群配置中设置可选字段 `businessSourcesSecret`，其值是与运行和迁移身份分离的 Kubernetes Secret 名称。该 Secret 包含键 `business_sources.json` 及各来源独立的令牌文件。来源配置中填写 `/etc/oncall-sources/<文件名>` 作为令牌绝对路径。模板只为 API 主容器注入 `BUSINESS_SOURCES_PATH` 并只读挂载此卷，监控边车和 Worker 看不到接收凭据。未设置时不挂载。密钥轮换需等待每个节点完成投影更新并逐个确认。

```powershell
python -m app.services.catalog_schema config/service_catalog.example.json
python -m app.services.business_sources config/business_sources.example.json --catalog config/service_catalog.example.json --structure-only
python -m app.services.business_sources D:/oncall-config/business_sources.json --catalog D:/oncall-config/service_catalog.json
```

前两条只检查结构，最后一条请在能读取挂载文件的 API 环境运行并换成实际路径。默认预检检查每个启用来源的凭据文件与跨来源冲突，出现阻断项返回非零退出码。平台运行时还会核对平台认证开关与其他应用凭据。工具不发起网络请求，不输出凭据内容和挂载路径。

登录管理员账号，检查来源模式、就绪状态、规则、依赖和缺失项。通过预览提交脱敏后的告警批次，核对每条映射与拒绝原因。预览不创建任务，不写入消息队列。预览结果中的 `valid` 描述批次与规则是否匹配，`ready` 描述接收器是否就绪，正式投递需要同时满足两项。

## 3. 影子试运行与正式投递

在 Alertmanager 的目标接收器中使用独立 Bearer 凭据文件，保留恢复通知。以下片段需要替换域名与文件路径。发送方和接收方挂载的密钥内容相同，路径可以不同。

```yaml
receivers:
  - name: commerce-oncall
    webhook_configs:
      - url: https://oncall.example.invalid/api/alerts/sources/staging-commerce
        send_resolved: true
        http_config:
          authorization:
            type: Bearer
            credentials_file: /run/secrets/commerce-oncall
```

仅将获准服务、对应环境与已登记规则分发到该接收器。每批 1 至 100 条且不超过 1 MiB，禁止截断。若上游超出限制，请拆分分组，避免丢弃未发送的告警。示例仅在影子模式预览或专供演练的预生产环境使用。

```json
{
  "alerts": [
    {
      "status": "firing",
      "labels": {
        "service": "checkout",
        "alertname": "CheckoutHighP95",
        "environment": "staging",
        "severity": "warning",
        "instance": "demo-1"
      },
      "startsAt": "2026-12-29T03:00:00Z",
      "fingerprint": "sample-period-1"
    }
  ]
}
```

| 模式 | 用途 | 行为 |
| --- | --- | --- |
| `shadow` | 联调、灰度前验证 | 仅校验身份和完整批次。告警和恢复均不入库，不调用模型 |
| `live` | 正式投递 | 需要开启平台认证。创建诊断及 Outbox 事件，重复通知沿用任务，匹配的恢复结束告警周期 |
| `drain` | 排空 | 需要开启平台认证。仅接收全部为 resolved 的批次。退出前应在上游将新触发与恢复分组分开 |
| `disabled` | 停用 | 拒绝新请求。已受理任务按既有流程继续执行 |

1. 先预览样例及脱敏真实批次，再进入影子运行。对照上游发送次数以及按来源、模式和结果统计的 `oncall_source_batches_total`。计数器区分 `accepted`、`denied`、`invalid` 与 `unavailable`，不使用任意上报标签。没有可用来源配置或未知路径时，不会生成来源标签。计数器按请求批次统计，数据库按告警任务和重复投递统计。
2. 使用隔离预生产环境切换到正式投递。重投相同批次，核对重复计数且不重复入队。发送相同指纹、起始时间、服务和规则的恢复通知，设置 `status=resolved` 和有效 `endsAt`。确认只有该来源的周期被恢复。核对模型预算、值班工作台和真实通知链路后，再由业务负责人授权小流量生产投递。
3. 接收器使用每条告警的 `labels`。至少提供 `service`、`job` 或 `app` 之一，填写多项时必须全部映射到同一个获准服务。别名与作业名按服务目录解析。若提供 `environment` 或 `env`，必须与来源一致。禁止用自定义标签声明平台的来源身份。禁止混入其他路由。一次请求任一告警校验失败，整个批次拒绝。
4. 入库只保留规范服务、规则、必要的实例与优先级等标签、脱敏摘要与描述、时间及指纹摘要。未指定指纹时按原始标签生成摘要，恢复需保持标签一致。来源、环境及配置修订由服务端生成。修订摘要包含来源、模式和获准服务的目录设置，不包含接入密钥。改变密钥或模式不创建新的告警周期。Worker 再次核对服务、规则以及独立的采集映射摘要。若同名服务的监控作业、指标表达式或日志配置已变更，旧任务将停止查询并记录失败。更新此类配置前应先排空任务，出现版本漂移时核对旧版映射与在途任务，再决定是否恢复原映射重试。
5. 批次预检通过后按任务独立提交事务。202 表示已完成当前模式允许的接入工作，不能据此判定诊断成功。若持久化中断，部分任务可能已提交。收到 503 时退避后重投原批次并检查任务，不要改指纹或起始时间。重投可能增加通知计数。收到 401、413、415、422 时优先排查身份、大小、媒体类型与映射。跨进程并发发送同一周期时，上游需保持先触发后恢复的顺序。

## 4. 轮换与回退

来源文件与凭据在请求时重新读取，目录映射随应用部署加载。新增服务或修改规则时，按发布手册更新所有 API 和 Worker。通过原子替换配置和挂载文件进行密钥轮换。先将 `token_files` 添加第二个独立文件，核对各 API 实例后切换发送方，确认新密钥生效后撤掉旧路径及旧凭据。文件失效、凭据重复和配置异常会拒绝授权，不沿用旧缓存。

停止接入时先暂停新流量，使用 `drain` 接收剩余恢复，核对在途任务和未恢复周期后切至 `disabled`。紧急撤销时直接撤掉密钥并停用入口，手工追踪缺失恢复。回退不能自动撤回已受理的任务。停用前请核对仍待审批的真实处置。

## 从服务目录生成 Alertmanager 配置

从仓库根目录执行。以下命令只在本地校验示例并生成一个新文件。发送端和接收端的挂载路径可以不同，两端令牌必须对应。配置格式采用 YAML 兼容的 JSON，可交给 `amtool` 检查。[Alertmanager 路由与接收器配置](https://prometheus.io/docs/alerting/latest/configuration/)

```powershell
python -m oncall_ops.onboarding --source staging-commerce --origin https://staging.oncall.example --catalog config/service_catalog.example.json --sources config/business_sources.example.json --sample config/business_alert.example.json --sender-token-file /run/secrets/commerce --out ../commerce.yml
amtool check-config ../commerce.yml
amtool --no-version-check --enable-feature=utf8-strict-mode config routes test --config.file=../commerce.yml --verify.receivers=business-staging-commerce environment=staging oncall_route=diagnosis service=checkout alertname=CheckoutHighP95
amtool --no-version-check --enable-feature=utf8-strict-mode config routes test --config.file=../commerce.yml --verify.receivers=unmatched environment=production oncall_route=diagnosis service=checkout alertname=CheckoutHighP95
```

- 来源必须已登记，处于 `shadow` 或 `live` 模式且已声明凭据文件。生成器检查目录、服务和规则，校验样例标签，不读取密钥、不探测网关、不部署。只允许 HTTPS 域名和可选端口。`--local-lab` 仅允许预生产的 HTTP 回环地址。
- 每条子路由同时精确匹配 `environment`、`oncall_route=diagnosis`、规范 `service` 和 `alertname`。发送方开启恢复通知，关闭重定向，使用绝对路径引用令牌。启用前需另行核对实际挂载、目标证书、接收方授权与采集权限。
- **请勿直接覆盖有值班通知的配置。** 独立验证文件的默认接收器 `unmatched` 不发通知。合入既有路由树时保留原来的兜底和通知链，检查分组继承、子路由顺序和 `continue`。在测试环境分别发送匹配、不匹配、重复和恢复批次，核对原通知仍按预期送达。回退时撤下新增的分支和接收器，遵循上面的排空流程。

## 如何判定接入就绪

在「业务接入」按来源查看服务验收。窗口按新建任务时间划分，当前版本同一周期内必须具备接收器标识、匹配的采集映射、已发布消息、完成的诊断、匹配恢复以及含有效观测的当前轮次发布复盘。单个服务至少验证一条完整周期，每个服务都要通过。旧版本和窗口前仍在排队或未恢复的任务会阻止通过，已被移除的服务也要单独核查。

诊断任务与消息的发布确认分别记录。即使任务已经完成，只要首次投递、重试、恢复投递或死信消息仍在等待发布或确认，就要阻止通过。`delivery_backlog` 按受影响的告警周期去重，包含旧版本和窗口外的积压，不计处置等其他消息。先核对 Publisher、RabbitMQ 和 Outbox 状态，待消息发布确认后再刷新。

这里衡量接入链路。即使返回证据不足，真实完成并复盘的演练仍能验证链路。它没有生产样本资格。验收结果只读，不能代替变更审批或自动放量。可从[隔离容器联调](fleet.md)开始，再单独核对[故障评测](field-cases.md)。

## 管理接口

| 接口 | 授权与返回值 |
| --- | --- |
| `GET /api/aiops/sources` | 管理员浏览器会话，返回接入清单与缺失项，不返回密钥、文件路径及原始表达式 |
| `GET /api/aiops/sources/{id}/acceptance?days=7` | 管理员浏览器会话，1 至 90 天的服务级核对，返回版本、计数、阻断原因和整体就绪状态 |
| `GET /api/aiops/source-activity` | 管理员浏览器会话，默认按近 7 天新建周期汇总累计通知、未恢复、排队和失败量，days 可设 1 至 90。旧周期后续重投不会计入该窗口 |
| `POST /api/aiops/sources/{id}/preview` | 管理员浏览器会话和 CSRF 头，接收原始 JSON 结构，返回每条告警的规范服务、规则、状态和提示 |
| `POST /api/alerts/sources/{id}` | 指定来源独立 Bearer 令牌，Content-Type 为 application/json。返回模式、告警数和任务编号，影子模式或仅恢复时编号为空 |
