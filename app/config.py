"""配置管理模块

使用 Pydantic Settings 实现类型安全的配置管理
"""

from pathlib import Path
from typing import Any

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 应用配置
    app_name: str = "AI OnCall 智能运维诊断平台"
    app_version: str = "1.2.1"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = 9900
    expose_api_docs: bool = False

    # PostgreSQL：持久化诊断任务、步骤、证据和报告
    database_url: str = "postgresql+asyncpg://invalid:invalid@127.0.0.1:5432/oncall"
    database_auto_create: bool = True
    database_connect_retries: int = 15
    database_connect_retry_seconds: float = 2.0
    database_pool_size: int = 10
    database_max_overflow: int = 20
    readiness_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    rag_context_budget: int = Field(default=16000, ge=2000, le=100000)
    model_max_input_bytes: int = Field(default=65536, ge=4096, le=1048576)
    tool_result_max_bytes: int = Field(default=16384, ge=1024, le=65536)
    diagnosis_max_model_calls: int = Field(default=24, ge=1, le=100)
    diagnosis_max_model_input_bytes: int = Field(default=262144, ge=4096, le=4194304)
    diagnosis_input_cny_per_million: float | None = Field(default=None, ge=0, le=1000000, allow_inf_nan=False)
    diagnosis_output_cny_per_million: float | None = Field(default=None, ge=0, le=1000000, allow_inf_nan=False)
    chat_max_concurrent: int = Field(default=4, ge=1, le=100)
    chat_max_waiting: int = Field(default=16, ge=0, le=1000)
    chat_queue_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    provider_cooldown_seconds: float = Field(default=30.0, gt=0, le=300)
    # Shared provider-account quota. Scope is a public label, never a credential.
    shared_model_quota_enabled: bool = False
    shared_model_quota_scope: str = Field(default="provider-account", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    shared_model_quota_concurrency: int = Field(default=4, ge=1, le=1000)
    shared_model_quota_calls_per_minute: int = Field(default=60, ge=1, le=100000)
    shared_model_quota_input_bytes_per_minute: int = Field(default=1048576, ge=1, le=1073741824)
    shared_model_quota_lease_seconds: float = Field(default=150.0, gt=0, le=86400)
    shared_model_quota_renew_seconds: float = Field(default=30.0, gt=0, le=3600)
    oncall_data_root: str = ""
    oncall_config_root: str = ""
    usage_tracking_enabled: bool = True
    usage_data_origin: str = Field(default="real", pattern="^(real|evaluation)$")

    # Celery / RabbitMQ 独立诊断队列
    celery_broker_url: str = "amqp://invalid:invalid@127.0.0.1:5672//"
    celery_default_queue: str = "diagnosis.default"
    celery_critical_queue: str = "diagnosis.critical"
    celery_dead_letter_queue: str = "diagnosis.dead-letter"
    celery_task_soft_time_limit: int = 1740
    celery_task_time_limit: int = 1800
    celery_task_max_retries: int = Field(default=5, ge=0)
    diagnosis_lease_seconds: int = 90
    diagnosis_heartbeat_seconds: int = 30
    diagnosis_recovery_interval_seconds: int = Field(default=15, ge=1, le=3600)
    diagnosis_recovery_batch_size: int = Field(default=20, ge=1, le=100)
    diagnosis_delivery_max_retries: int = Field(default=12, ge=1, le=100)
    # Legacy Celery countdowns can be up to 300 seconds.
    diagnosis_retry_stale_seconds: int = Field(default=360, gt=300, le=86400)
    outbox_poll_interval_seconds: float = 1.0
    rabbitmq_management_url: str = "http://127.0.0.1:15672"
    rabbitmq_default_user: str = "oncall"
    rabbitmq_default_pass: str = ""
    queue_observer_interval_seconds: float = 15.0

    # The control credential is mounted only on the isolated remediation worker.
    remediation_mode: str = "dry_run"
    remediation_adapter: str = "dry_run"
    remediation_control_origin: str = ""
    remediation_control_token_file: str = ""
    celery_remediation_queue: str = "remediation.control"
    remediation_approval_expiry_seconds: int = Field(default=900, ge=1, le=86400)
    remediation_default_cooldown_seconds: int = Field(default=900, ge=0, le=86400)
    remediation_max_actions_per_diagnosis: int = Field(default=2, ge=1, le=10)
    remediation_global_active_limit: int = Field(default=5, ge=1, le=100)
    remediation_execution_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    remediation_verification_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    remediation_worker_lease_seconds: int = Field(default=300, ge=30, le=7200)
    remediation_evidence_max_age_seconds: int = Field(default=600, ge=1, le=3600)
    remediation_evidence_clock_skew_seconds: int = Field(default=30, ge=0, le=60)

    # LangGraph durable checkpoints. The explicit URL uses psycopg syntax;
    # when empty it is derived from DATABASE_URL.
    langgraph_checkpoint_enabled: bool = True
    langgraph_checkpoint_database_url: str = ""

    # DashScope 配置
    dashscope_api_key: str = ""  # 默认空字符串，实际使用需从环境变量加载
    dashscope_model: str = "qwen-max"
    llm_request_timeout: float = Field(default=120.0, gt=0, le=86370)
    dashscope_embedding_model: str = "text-embedding-v4"  # v4 支持多种维度（默认 1024）

    # Milvus 配置
    milvus_host: str = "localhost"
    milvus_port: int = 19530
    milvus_timeout: int = 10000  # 毫秒

    # RAG 配置
    rag_top_k: int = 3
    rag_model: str = "qwen-max"  # 使用快速响应模型，不带扩展思考

    # 文档分块配置
    chunk_max_size: int = 800
    chunk_overlap: int = 100

    # MCP 服务配置（transport: stdio | sse | streamable-http）
    # 腾讯云托管 MCP 的 URL 通常含 /sse/，需使用 sse；本地 FastMCP 使用 streamable-http
    mcp_cls_transport: str = "streamable-http"
    mcp_cls_url: str = "http://localhost:8003/mcp"
    mcp_cls_token: str = Field(default="", repr=False)
    mcp_cls_gateway_host: str = "127.0.0.1"
    mcp_monitor_transport: str = "streamable-http"
    mcp_monitor_url: str = "http://localhost:8004/mcp"

    # Prometheus
    prometheus_base_url: str = "http://127.0.0.1:9090"
    prometheus_request_timeout: float = 10.0

    # Alertmanager / service catalog
    alertmanager_webhook_token: str = ""
    service_catalog_path: str = "config/service_catalog.json"
    business_sources_path: str = ""
    public_sources_path: str = "config/public_sources.json"
    public_data_monitor_enabled: bool = True
    public_data_monitor_interval_seconds: int = Field(default=900, ge=60, le=86400)
    public_data_request_timeout_seconds: float = Field(default=20.0, gt=1, le=120)
    public_data_max_bytes: int = Field(default=2 * 1024 * 1024, ge=65536, le=16 * 1024 * 1024)
    diagnosis_abstain_threshold: float = Field(default=0.62, ge=0.0, le=1.0)
    cls_log_spool_enabled: bool = False
    log_service_name: str = "ai-oncall-agent"

    # Local end-to-end diagnostics only. Keep disabled outside an isolated test environment.
    fault_injection_enabled: bool = False

    # 安全配置
    # API Key 认证：为空且 auth_enabled=True 时拒绝所有受保护请求（防误配裸奔）
    api_key: str = ""
    auth_enabled: bool = True
    trusted_hosts: str = "localhost,127.0.0.1,host.docker.internal,testserver"
    max_request_body_bytes: int = 12 * 1024 * 1024
    request_body_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    max_upload_bytes: int = 10 * 1024 * 1024
    max_archive_uncompressed_bytes: int = 50 * 1024 * 1024
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 120
    rate_limit_expensive_per_minute: int = 20
    rate_limit_upload_per_minute: int = 5
    rate_limit_login_per_minute: int = 5
    # Human browser authentication. API keys remain available for service calls.
    web_login_enabled: bool = False
    admin_username: str = "admin"
    admin_password: str = ""
    allow_weak_admin_password: bool = False
    session_cookie_name: str = "oncall_session"
    csrf_cookie_name: str = "oncall_csrf"
    session_ttl_hours: int = 8
    session_remember_days: int = 7
    session_cookie_secure: bool = False
    login_max_failures: int = 5
    login_lock_minutes: int = 15
    # Read-only organization directory and opt-in OIDC. Never derive URLs from an HTTP request.
    team_isolation_enabled: bool = False
    organization_path: str = "config/organization.json"
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_authorize_url: str = ""
    oidc_token_url: str = ""
    oidc_jwks_url: str = ""
    oidc_redirect_uri: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    oidc_flow_secret: str = Field(default="", repr=False)
    # 允许索引的根目录（逗号分隔），index_directory 仅允许访问这些目录的子树
    allowed_index_roots: str = "uploads,aiops-docs"

    # CORS 配置
    # 允许的跨域来源（逗号分隔）；生产应填具体域名（如 https://oncall.example.com）
    # 留空表示禁止所有跨域，仅同源可访问
    cors_allowed_origins: str = ""
    # 允许的方法（逗号分隔）；按最小权限只开实际需要的方法
    cors_allowed_methods: str = "GET,POST,DELETE"
    # 允许的请求头（逗号分隔）；按最小权限只开实际需要的头
    cors_allowed_headers: str = "Content-Type,X-API-Key,X-CSRF-Token,Accept"

    @model_validator(mode="after")
    def validate_shared_quota(self):
        if self.shared_model_quota_lease_seconds < self.llm_request_timeout + 30:
            raise ValueError("shared model lease must cover request timeout plus 30 seconds")
        if self.shared_model_quota_renew_seconds >= self.shared_model_quota_lease_seconds / 2:
            raise ValueError("shared model renewal must be less than half the lease")
        for value in (self.oncall_data_root, self.oncall_config_root):
            if value and not Path(value).is_absolute():
                raise ValueError("managed data/config roots must be absolute paths")
        return self

    def resolve_data_path(self, path: str | Path) -> Path:
        return (Path(self.oncall_data_root or Path.cwd()) / path).resolve()

    def resolve_config_path(self, path: str | Path) -> Path:
        return (Path(self.oncall_config_root or Path.cwd()) / path).resolve()

    @property
    def upload_dir(self) -> Path:
        return self.resolve_data_path("uploads")

    @property
    def cors_origin_list(self) -> list[str]:
        """解析允许的跨域来源列表。"""
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def cors_method_list(self) -> list[str]:
        """解析允许的方法列表。"""
        return [m.strip() for m in self.cors_allowed_methods.split(",") if m.strip()]

    @property
    def cors_header_list(self) -> list[str]:
        """解析允许的请求头列表。"""
        return [h.strip() for h in self.cors_allowed_headers.split(",") if h.strip()]

    @property
    def allowed_index_root_list(self) -> list[str]:
        """解析允许的索引根目录列表。"""
        return [r.strip() for r in self.allowed_index_roots.split(",") if r.strip()]

    @property
    def trusted_host_list(self) -> list[str]:
        """解析允许的 Host 请求头列表。"""
        return [h.strip() for h in self.trusted_hosts.split(",") if h.strip()]

    @property
    def checkpoint_database_url(self) -> str:
        """Return a psycopg-compatible URL for LangGraph checkpoints."""
        if self.langgraph_checkpoint_database_url:
            return self.langgraph_checkpoint_database_url
        return self.database_url.replace("postgresql+asyncpg://", "postgresql://", 1)

    @property
    def mcp_servers(self) -> dict[str, dict[str, Any]]:
        """获取完整的 MCP 服务器配置"""
        return {
            "cls": {
                "transport": self.mcp_cls_transport,
                "url": self.mcp_cls_url,
                **({"headers": {"Authorization": f"Bearer {self.mcp_cls_token}"}}
                   if self.mcp_cls_token else {}),
            },
            "monitor": {
                "transport": self.mcp_monitor_transport,
                "url": self.mcp_monitor_url,
            },
        }


# 全局配置实例
config = Settings()
