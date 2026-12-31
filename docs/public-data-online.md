# 公开数据在线检测

## 能力范围

公开数据监视器从 `config/public_sources.json` 读取 HTTPS JSON 源，经过来源白名单、大小限制、超时、禁止重定向和统一结构校验后，输出 `oncall.public.observation.v1` 观测。观测只描述公开源的事件状态，不能单独形成生产根因结论。

默认源包括 Google Cloud Status 和 GitHub Status。每个源的 `interval_seconds` 控制定时检查周期，默认 15 分钟。

## 管理接口

- `GET /api/public-data/status` 查看最近检查结果
- `GET /api/public-data/sources` 查看已登记来源
- `POST /api/public-data/check` 立即执行一次检查

接口要求管理员浏览器会话。公开源检查失败会保留错误状态，不会伪造空事件或把失败当成无事故。

## 与诊断的边界

公开状态事件可以作为补充上下文，不能替代业务服务的指标、日志、链路、变更和依赖证据。生产诊断仍需经过证据校验、置信度校准和弃答门禁。

## 本次真实检查

2026-12-31 的真实在线检查中，Google Cloud Status 返回 8 条已归档事件，GitHub Status 返回 50 条事件，两个源均为 HTTP 200，当前没有活跃事件。快照保存在 `static/public-live-status-v1.json`，其 `production_eligible` 保持为 `false`。
