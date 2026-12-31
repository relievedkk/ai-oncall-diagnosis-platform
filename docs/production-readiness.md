# 生产就绪清单

这份清单是发布前的唯一状态基线。历史阶段文档中的数字不应替代本清单的当前证据。

## P0 发布基线

- [x] Python 与前端锁定依赖文件存在
- [x] 结果收据具备 fsync 和不可覆盖语义
- [x] Windows 禁止硬链接时使用独占写入回退
- [x] 留出集临时目录使用短路径名
- [x] 发布预检命令为 `python scripts/release_preflight.py`
- [x] `pytest -q` 全部通过（2027-01-01 本地验收，2377 项收集，2291 项通过，86 项因外部依赖缺失按测试声明跳过，退出码 0）
- [x] `alembic upgrade head` 与 `alembic check` 在目标数据库通过（本地 PostgreSQL 容器，head `20261230_0017`）
- [x] `/live` 与 `/ready` 在发布环境通过（API `127.0.0.1:9900`，`/live=200`，认证 `/ready=200`）

本轮本地验收补充说明如下。

- `python scripts/release_preflight.py` 通过，静态迁移头为 `20261230_0017`。
- `alembic upgrade head` 和 `alembic check` 已连接本地 PostgreSQL 并通过，未检测到新的升级操作。
- `/live` 返回 200。认证 `/ready` 返回 200，报告 PostgreSQL、Milvus、RabbitMQ 已连接，两个诊断队列均有消费者。
- 本机 Docker Desktop 依赖栈已启动并完成真实就绪探针。测试中仍保留对未配置外部环境的场景跳过，这些跳过不影响本次本地 P0 验收。

## P1 真实业务与容量

- [ ] Alertmanager、Prometheus、日志平台和 MCP 使用真实凭据完成联调
- [ ] PostgreSQL、RabbitMQ、Milvus 和对象存储完成故障切换演练
- [ ] 跨节点容量测试记录入口、队列、worker、SSE 和模型配额的端到端数据
- [ ] 备份恢复、RTO、RPO 和人工接管流程完成演练
- [ ] 修复控制器完成 HTTPS、证书轮换、幂等、回滚和审计验证
- [ ] 盲测报告完成内容重叠检查和置信区间计算

## P2 工程化与治理

- [x] 前端提供 `npm test`、`npm run test:static` 和静态资源清单生成命令
- [ ] 前端完成类型检查、构建产物发布和视觉回归
- [ ] 生产启用 Secure Cookie、TLS、SSO 和密钥轮换
- [ ] 多租户隔离、审计保留和数据删除策略完成评审
- [ ] SLO、错误预算、模型成本预算和容量告警接入值班流程

## 发布门槛

生产发布必须同时满足以下条件。

1. P0 没有未豁免的失败项
2. P1 真实环境演练全部留存证据
3. 盲测内容隔离已检查，服务、机理和联合命中的置信区间下界达到目标
4. 修复动作仍保持人工审批或受控自动化边界
5. 本文件、README 和看板使用同一版本号与证据链接
