# 企业登录与团队权限

原有本地登录、值班员账号和受信机器接口默认保持原样。团队隔离和企业单点登录分别通过 `TEAM_ISOLATION_ENABLED` 与 `OIDC_ENABLED` 开启，两者均要求 `AUTH_ENABLED=true`、`WEB_LOGIN_ENABLED=true`。只打开单点登录时，自动告警仍按原有规则共享。

## 划分团队

1. 按[账号手册](operators.md)为每位值班员创建独立的本地账号。保留仅由运维管理员持有的应急管理账号。机器密钥拥有部署级读取权限，不可下发给团队成员。
2. 将 [组织目录示例](../config/organization.example.json) 复制到服务器上 API 进程可读、仅配置管理员可写的位置。默认路径是配置根目录下的 `config/organization.json`。多实例使用同一份受控配置。真实组织文件不应提交到 Git 或镜像。
3. 按实际账号、[服务目录](../config/service_catalog.json)和历史告警检查服务 ID，使用正式服务 ID，区分大小写。每个服务只归属一个团队，一个人可加入多个团队。没有团队的普通账号不会看到任务。未分配服务只有全局账号可见。
4. 配置 `TEAM_ISOLATION_ENABLED=true`。需要自定义路径时设置 `ORGANIZATION_PATH`。先验证配置，随后在维护窗口同步重启全部 API 实例。组织文件在进程内缓存，不会自动重读。
5. 使用两个测试账号进入“组织与权限”，分别确认服务范围、自动告警数量、任务详情、事件流、交接和复盘。尝试跨团队访问具体任务时返回 404。禁用成员前先交接仍在处理的告警。

不启用企业登录时只需团队配置。

```json
{
  "teams": [
    {
      "id": "platform",
      "name": "平台运维",
      "members": ["duty.zhang"],
      "services": ["ai-oncall-agent"]
    }
  ]
}
```

### 权限边界

| 主体 | 访问范围 |
| --- | --- |
| 普通团队账号 | 仅所属团队服务的自动告警、工作台、详情、事件流、交接、复盘、统计和限定指标。具体写权限仍按账号角色、负责人和 CSRF 校验。团队账号无法访问全局手动诊断，包括自己过去创建的手动任务 |
| 全局管理员 | 查看团队配置与成员账号，查看自动告警、无归属旧任务及本人手动任务。其他用户的个人手动任务仍不可见 |
| 受信机器密钥 | 保留部署级服务和自动告警读取范围。不获得人员身份、交接与复盘写入权 |
| 未分配普通账号 | 可登录、查看自己的权限信息，服务和自动告警范围为空 |

团队账号使用服务端路由白名单。跨服务巡检、自由对话、知识库和上传、反馈统计、处置审批、调试和全局监控端点不向该类账号开放。新增功能必须先证明所有分支均使用团队范围，再加入白名单。`GET /api/auth/me` 对受限账号返回 `X-OnCall-Scope: team`，界面据此隐藏不可用入口。`GET /api/organization` 返回可见团队和服务，不公开身份源 subject，只有浏览器管理员能读取成员名单。

**同一部署的团队边界是任务归属和接口访问控制。** 原始告警内容、自动生成的自由文本、手册、指标模板和历史关联证据可能含其他系统的信息。服务转交后其历史任务也随当前归属转移。切换前应审核采集规则、服务标签可信度、报告和旧日志，清理共享设备历史缓存。要求组织间完全隔离时需使用独立部署、独立数据库、消息队列、向量库、凭据、日志与指标源。

## 接入 OpenID Connect

要求企业身份平台支持授权码模式、PKCE S256、`client_secret_basic`、`openid` 范围、RS256 签名的 ID Token 和 HTTPS 公钥集合。按管理员给定的固定地址配置，不能动态指定身份源、回调位置或公钥地址。将回调地址精确注册到身份平台，配置反向代理使用 HTTPS 并将对外主机加入 `TRUSTED_HOSTS`。避免代理与网关日志记录回调查询参数或 Cookie。

```dotenv
SESSION_COOKIE_SECURE=true
OIDC_ENABLED=true
OIDC_ISSUER=https://id.example.org
OIDC_AUTHORIZE_URL=https://id.example.org/authorize
OIDC_TOKEN_URL=https://id.example.org/token
OIDC_JWKS_URL=https://id.example.org/keys
OIDC_REDIRECT_URI=https://oncall.example.org/api/auth/sso/callback
OIDC_CLIENT_ID=oncall
```

从保密渠道单独注入 `OIDC_CLIENT_SECRET` 和至少 32 个字符的独立随机 `OIDC_FLOW_SECRET`。所有 API 实例需使用同一组值。不要复用机器密钥、客户端密钥或管理员口令。组织目录中的 `issuer` 必须与 `OIDC_ISSUER` 完全一致，`subjects` 按“小写本地用户名 → 该身份源签发的唯一 sub”登记。显示名、邮箱、外部角色和请求头均不能授予权限。

- 已映射账号须为已有、已启用且未锁定的值班员或只读成员。映射期间普通口令登录与旧口令会话不可使用。管理员保留独立的本地登录。系统不自动创建账号或提升权限。
- 登录页面根据 `GET /api/auth/sso` 显示入口。发起端点 `/api/auth/sso/start` 创建五分钟、仅 HTTPS 和 HttpOnly 的流程 Cookie。回调校验状态、签名、签发者、受众、时间与 nonce。身份平台必须保证授权码一次性。回调成功后沿用现有可撤销的 Web 会话和 CSRF 机制，数据库不保存身份平台的 Token。
- 每个浏览器同时保留一条待完成流程。回调超时、被拒绝或身份映射不符时回到登录页，不向浏览器返回身份平台的异常原文。登录、发起和回调共用现有登录速率限制，代理后按真实出口和峰值调整限流。
- 工作台退出仅撤销本地会话。企业身份源单点退出和自动离职同步未启用。离职时应**先禁用本地账号、撤销会话，再移除身份映射**。仅移除映射或关闭 OIDC 会恢复本地密码通道。全局管理员应定期核对外部授权和本地在岗名单。

## 验证与回退

在配置已生效的目标虚拟环境里运行以下命令。首个命令只检查目录和设置，不请求身份平台。第二个命令在隔离的测试配置下运行，使用本地 HTTP 传输替身和临时签名密钥，不连接生产身份源。

```powershell
python -c "from app.services.organization import validate_organization; validate_organization()"
python -m pytest --no-cov tests/test_organization.py
```

配置缺失、重复团队或服务、重复 subject、重复 JSON 键、不安全的地址及签发者不符均会阻止相应模式启动。预发布环境需实际验证登录、退出、停用、依赖超时、多团队不可见和管理员应急登录。回滚时优先恢复上一份经验证的组织文件、配置和应用版本。关闭团队隔离会扩大权限，不能作为一般故障的临时替代方案。
