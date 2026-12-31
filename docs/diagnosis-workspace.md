# 值班工作台查询

[接口与认证](api-and-security.md) · [认领和交接](handoff.md) · [界面设计与验收](interface-design.md)

值班员可以先查看最近 24 小时内仍在重试或进入死信的高优先级告警，再根据任务编号打开证据和操作记录。上线前先执行项目的 Alembic 迁移，工作台读取最新一条交接记录确定当前负责人。

```bash
curl --get 'http://localhost:9900/api/aiops/workspace' \
  -H "X-API-Key: ${ONCALL_TEST_API_KEY}" \
  --data-urlencode 'period=24h' --data-urlencode 'trigger=alertmanager' \
  --data-urlencode 'severity=critical' --data-urlencode 'status=retrying,dead_lettered'
```

## 查询参数

`GET /api/aiops/workspace` 默认按创建时间倒序返回 20 条任务。创建时间相同时按任务编号倒序排列。各筛选条件取交集，空值表示不限。

| 参数 | 含义 |
| --- | --- |
| `limit`、`offset` | 每页 1–100 条，偏移量 0–100000。切换筛选条件时将偏移量归零 |
| `q` | 在服务名、告警名、任务编号中查找包含指定文本的记录，最多 255 个字符。忽略大小写，`%` 和 `_` 按字面匹配 |
| `trigger` | `manual` 或 `alertmanager` |
| `alert_status` | `firing` 告警中、`resolved` 已恢复、`not_applicable` 不适用。与任务的执行状态分开筛选 |
| `activity` | 默认 `false`。传入 `true` 时附加任务创建趋势，按当前执行状态分组 |
| `status` | `queued`、`running`、`retrying`、`completed`、`interrupted`、`failed`、`dead_lettered`。使用英文逗号组合多个状态，可匹配其中任一状态 |
| `severity` | 按告警标签精确匹配，忽略大小写，最多 64 个字符。`none` 匹配未设置级别的任务 |
| `period` | 按创建时间计算的滚动时间窗，支持 `1h`、`24h`、`7d`、`30d`、`90d` 和 `all`。接口省略时查询所有时间，工作台默认最近 7 天 |
| `review` | `pending` 待跟进、`following` 跟进中、`reviewed` 已复核。`mine` 查当前登录用户负责的所有任务，包含已复核记录。机器凭据和关闭认证的本地模式没有个人认领身份，查询 `mine` 返回空列表 |

## 统计与明细

响应含 `jobs`、`limit`、`offset`、`total` 和 `status_counts`。其中 `total` 为所有筛选条件生效后的总数，`status_counts` 计算所有可见任务在其他条件下的状态分布，忽略 `status`，未出现的状态计零。假如可见任务中有 3 条完成、2 条重试，选择 `status=retrying` 后 `total` 为 2，状态栏仍可显示 3 条完成。PostgreSQL 在同一可重复读事务内执行聚合与分页。翻页期间如果有新任务入队，重新查询时页边界可能变化。

趋势与 `status_counts` 使用相同权限和筛选。选择执行状态后，页面只绘制所选状态的任务，状态分布保留其余状态的计数，可随时切回。点击“全部任务”清除执行状态。翻页不影响整段趋势。

| 时间范围 | 每段时长 | 段数 |
| --- | --- | --- |
| 最近 1 小时 | 2 分钟 | 30 |
| 最近 24 小时 | 1 小时 | 24 |
| 最近 7 天 | 6 小时 | 28 |
| 最近 30 天 | 1 天 | 30 |
| 最近 90 天 | 3 天 | 30 |
| 全部时间 | 根据最早可见记录向上取整至分钟、小时或天，至少 2 分钟 | 30 |

`activity.started_at` 为 UTC 起点，`interval_seconds` 为每段秒数，`bins` 从早到晚列出各段的状态计数。空时段是 `{}`。每段含起点、不含终点。最后一段包含查询时刻，对时钟偏差导致的越界记录按首尾段计数。前端按浏览器时区显示，滚动的 24 小时段可以跨自然日。

例如 `?period=7d&alert_status=firing&status=completed&activity=true` 可以找出执行已结束但告警仍未恢复的任务。曲线按任务创建时间分组。红色虚线表示这些任务中当前执行失败、中断或转入死信的数量。回看历史时，重试成功会改变原时段的结果。需要事件发生和恢复时间线时请查任务明细。

每条摘要保留任务编号、触发方式、告警信息、时间、尝试次数和模型用量，并提供以下字段。

- `handoff_status`、`handoff_version`、`assignee_id`、`assignee_name` 取自最新交接记录。没有记录时为待跟进、版本 0、负责人为空。认领与复核互相独立。
- `diagnosis_result` 只投影 `outcome`、`summary`、`root_cause_service`、`fault_type`、`diagnosis_complete`。摘要先脱敏，再截取前 240 个字符。尚无结构化报告时为 `null`。
- 任务 `completed` 表示执行结束。应单独阅读 `outcome`，例如 `insufficient_evidence` 表示现有证据不足，`no_active_alerts` 表示扫描未发现活跃告警。告警恢复由 `alert_status` 和 `resolved_at` 表达。

工作台查询不读取证据、步骤和报告正文。用 `GET /api/aiops/jobs/{diagnosis_id}` 获取完整 `diagnosis_result`、`evidence`、`steps` 和 `report`。原 `GET /api/aiops/jobs` 仍返回 `{"jobs": [...]}` 形式的基础摘要。

## 可见范围

下表适用于默认部署。启用[团队隔离](organization.md)后，团队受限账号只能看到授权服务的自动告警。未归属团队的账号没有可见任务，手动任务、全局巡检和共享知识库对受限账号关闭。范围外的详情、订阅、交接和复盘返回 404。

搜索、统计、旧列表、详情、SSE 和交接共用任务归属规则，读取权限在计数、排序、分页之前生效。

| 任务 | 可见主体 |
| --- | --- |
| 自动告警 | 当前部署内的已认证团队成员及机器凭据 |
| 带归属的手动任务 | 创建者。其他账号即使是管理员也无权查看。机器凭据以密钥摘要标识，轮换后新凭据不再匹配原凭据创建的任务 |
| 没有归属的历史手动任务 | 沿用旧订阅兼容规则，浏览器管理员、受信机器凭据及关闭认证的本地开发模式可读 |

兼容入口 `POST /api/aiops` 和持久任务入口 `POST /api/aiops/jobs` 都记录创建主体。关闭认证时主体为 `local-development`，只适用于本地开发。读取受限任务返回 403，缺失任务返回 404，参数无效返回 422。交接写入仍需要已登录的浏览器会话和 CSRF 校验。
