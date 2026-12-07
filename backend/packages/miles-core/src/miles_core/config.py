"""全局配置（环境变量 / .env），供 API、Worker、RAG 解析与向量库共用。"""

import os
from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/.env（本地开发）优先，其次项目根 .env（Docker Compose）
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_PROJECT_ROOT = _BACKEND_DIR.parent
_ENV_FILES = (
    _PROJECT_ROOT / ".env",
    _BACKEND_DIR / ".env",
)

#: 生产环境若仍使用这些占位值，视同未配置密钥（``.env.example`` 的默认值必须一并拦住）。
_WEAK_SECRET_KEYS = frozenset(
    {
        "change-me",
        "changeme",
        "change_me",
        "secret",
        "secret-key",
        "change-me-in-production-use-openssl-rand-hex-32",
    }
)
_MIN_SECRET_KEY_LENGTH = 32
_PRODUCTION_ENVS = frozenset({"production", "prod"})
#: 明确声明为本地/测试的环境：允许沿用占位密钥，避免本地与 CI 被迫配置。
#: 不在此白名单且非生产的环境（含 ``APP_ENV`` 漏配 / 拼错）一律按严格处理 —— 失败关闭。
_DEV_ENVS = frozenset({"development", "dev", "local", "test", "testing", "ci"})


# 从环境变量 / ``.env`` 加载的全局配置；经 ``get_settings`` 缓存为单例。
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=[str(p) for p in _ENV_FILES if p.exists()] or ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "MilesAi"
    app_description: str = "一体化 AI 智能编排与 RAG 应用平台 REST API"
    app_env: str = "development"
    debug: bool = True
    # 应用日志级别：DEBUG | INFO | WARNING | ERROR（见 miles_core.logging）
    log_level: str = "INFO"
    # HTTP 访问日志中间件（见 miles_core.web.middlewares.access_log）
    log_http_access: bool = True
    secret_key: str = "change-me"
    api_host: str = "0.0.0.0"
    api_port: int = 8000

    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7
    agent_api_debug_token_ttl_hours: int = 24

    # 密码登录防爆破（见 miles_core.auth.login_guard）：窗口期内失败达到上限即 429。
    login_failure_window_seconds: int = 900
    login_max_failures: int = 5

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_db: str = "milesai"

    # 连接池（默认值即 SQLAlchemy 原默认，显式写出以便按环境调整）。
    # 注意对话/生成链路的事务会跨越 LLM / 厂商 API 调用（可达数十秒），因此单个
    # 并发请求会长时间占住一个连接；并发数接近 pool_size + max_overflow 时，后续
    # 请求要等满 pool_timeout 才抛 TimeoutError（且与列表页等请求共用同一个池）。
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: float = 30.0

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str = ""
    redis_db: int = 0
    langgraph_redis_db: int = 0
    langgraph_redis_checkpoint: bool = True

    # 对象存储：S3 兼容 API（MinIO / OSS / AWS S3 等）
    object_storage_backend: str = "s3"
    object_storage_endpoint: str = "localhost:9000"
    object_storage_access_key: str = "minioadmin"
    object_storage_secret_key: str = "minioadmin"
    object_storage_bucket: str = "milesai"
    object_storage_secure: bool = False
    object_storage_region: str = ""

    # 向量存储：weaviate | milvus | pgvector（均经 LangChain 集成）
    vector_store_backend: str = "weaviate"
    weaviate_host: str = "localhost"
    weaviate_port: int = 8080
    weaviate_scheme: str = "http"
    milvus_uri: str = "http://localhost:19530"
    milvus_token: str = ""
    milvus_db_name: str = "default"

    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    # 全局任务超时（秒）：soft 触发 SoftTimeLimitExceeded；hard 强制终止 Worker 子进程
    celery_task_soft_time_limit_sec: int = 3600
    celery_task_time_limit_sec: int = 3660
    celery_ingest_soft_time_limit_sec: int = 1800
    celery_ingest_time_limit_sec: int = 1860
    celery_generative_soft_time_limit_sec: int = 7200
    celery_generative_time_limit_sec: int = 7260

    # 生视频：True 时工具/流程节点提交 Celery 异步任务；False 时同步阻塞（调试）
    generative_video_async: bool = True
    # 生图：True 时工具/流程节点提交 Celery 异步任务；False 时同步阻塞（调试）
    generative_image_async: bool = True

    # 工作台智能体对话 WebSocket（关闭时前端回退 HTTP POST /chat）
    agent_chat_websocket_enabled: bool = True
    # 对话 WS 断线续传：每会话事件环缓条数与空闲 TTL（秒）
    agent_chat_ws_event_buffer_size: int = 256
    agent_chat_ws_event_buffer_ttl_sec: int = 600
    #: True：环缓镜像到 Redis，多 worker 重连可重放；失败时回落本机内存
    agent_chat_ws_redis_snapshot_enabled: bool = True
    # 直连 / tool_agent：从 PG 会话注入历史时的字符预算与条数上限（粗估 token ≈ chars/2）
    agent_chat_history_max_chars: int = 8000
    agent_chat_history_max_messages: int = 40

    # CORS 来源白名单（逗号分隔，精确匹配）：同时用于 CORS 中间件与异常响应头，
    # 生产部署务必包含所有前端地址（见 ui/admin/README.md）。
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:3001,http://127.0.0.1:3001,http://localhost:3002,http://127.0.0.1:3002"
    # 是否允许跨域请求携带凭证（Cookie / TLS 客户端证书参与 CORS 凭证判定）。
    # 本项目认证走 Bearer Header、不使用 Cookie，故默认关闭；开启前须先收窄 cors_origins。
    cors_allow_credentials: bool = False

    # 出站「允许连接本机/内网」总开关，作用域为**所有出站路径**：MCP 端点、HTTP 工具、
    # 技能包 Git 导入（见 miles_core/url_security.py）。生产建议 false，防 SSRF。
    outbound_allow_private_hosts: bool = True

    # MCP Runner（STDIO 沙箱）：独立服务，API 不 subprocess 用户命令
    mcp_runner_enabled: bool = False
    mcp_runner_url: str = "http://localhost:8090"
    mcp_runner_token: str = ""
    mcp_runner_max_concurrent_per_tenant: int = 3
    mcp_runner_command_whitelist: str = "npx,node,python,python3"
    #: npx 包白名单（逗号分隔）；空则用官方 MCP 默认包；``*`` 放行任意包
    mcp_runner_npx_package_whitelist: str = (
        "@modelcontextprotocol/server-filesystem,"
        "@modelcontextprotocol/server-memory,"
        "@modelcontextprotocol/server-everything,"
        "@modelcontextprotocol/server-fetch,"
        "@modelcontextprotocol/server-sequential-thinking"
    )

    seed_admin_username: str = "admin"
    seed_admin_password: str = "admin123"
    seed_admin_email: str = "admin@local.dev"
    seed_tenant_name: str = "默认租户"
    seed_platform_admin_username: str = "platform"
    seed_platform_admin_password: str = "admin123"

    # 应用市场审核：platform（SaaS 默认）| tenant | off
    marketplace_review_mode: str | None = None
    marketplace_review_tenant_id: str | None = None
    # designated：仅 MARKETPLACE_REVIEW_TENANT_ID 可审；publisher：仅发布方租户可审
    marketplace_review_scope: str = "designated"

    # local：Sentence-Transformers；litellm：云端 embedding API（如 dashscope/text-embedding-v4）
    embedding_backend: str = "local"
    embedding_model_name: str = "BAAI/bge-base-zh-v1.5"
    embedding_litellm_model: str = "dashscope/text-embedding-v4"
    embedding_litellm_api_key: str = ""
    embedding_litellm_api_base: str | None = None
    # LiteLLM 日志级别（默认 ERROR，避免未安装 botocore 时的 Bedrock/SageMaker 预加载警告）
    litellm_log: str = "ERROR"
    # 新建知识库写入的向量维度（local BGE=768；dashscope v3 等常用 1024）
    embedding_vector_dimension: int = 768
    default_chunk_size: int = 500
    default_chunk_overlap: int = 50

    # SMTP 邮件告警（可选）
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "milesai@localhost"
    smtp_tls: bool = True

    # 技能包文件根目录（相对 backend 目录或绝对路径）
    skills_data_root: str = ".data/skills"

    # 解析：pypdf（默认）| docling（依赖随 miles-ai 声明）；见 miles_ai.rag.parse.loaders
    parse_pdf_backend: str = "pypdf"
    # docling 失败或未安装时，PDF 是否回退 pypdf（Office 无 docling 则直接报错）
    parse_docling_fallback_pypdf: bool = True

    # OpenTelemetry OTLP 导出（依赖由 miles-server 无条件声明；启用需配置 endpoint）
    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "milesai-api"

    @property
    def database_url(self) -> str:
        """异步驱动（asyncpg）SQLAlchemy DSN。"""
        return f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def database_url_sync(self) -> str:
        """同步驱动 SQLAlchemy DSN（脚本 / Celery Worker）。"""
        return f"postgresql://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def redis_url(self) -> str:
        """通用 Redis DSN（缓存 / Celery broker），按需拼接密码。"""
        if self.redis_password:
            return f"redis://:{self.redis_password}@{self.redis_host}:{self.redis_port}/{self.redis_db}"
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def langgraph_redis_url(self) -> str:
        """LangGraph checkpoint 专用 Redis DSN（可独立 db）。"""
        if self.redis_password:
            return f"redis://:{self.redis_password}@{self.redis_host}:{self.redis_port}/{self.langgraph_redis_db}"
        return f"redis://{self.redis_host}:{self.redis_port}/{self.langgraph_redis_db}"

    @property
    def cors_origin_list(self) -> list[str]:
        """CORS 白名单：按逗号拆分并去除空白项。"""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _require_strong_secret_key(self) -> "Settings":
        """非本地环境拒绝弱 / 占位 ``SECRET_KEY``：宁可启动失败，也不带病上线。

        JWT（含运营后台令牌）与敏感字段加密都从 ``secret_key`` 派生；漏配或沿用
        ``.env.example`` 的占位值等于把签名密钥公开，攻击者可自行签发任意身份。

        判据只看 ``app_env``：显式声明为本地/测试（``_DEV_ENVS`` 且非生产）才宽松，
        其余一律严格 —— 这样 ``APP_ENV`` 漏配或拼错时是**失败关闭**，而不是静默放行。
        不再把 ``debug`` 当放宽条件：本地为了走生产代码路径而设 ``DEBUG=false`` 很常见，
        那不是「可能上线」的信号。
        """
        env = (self.app_env or "").strip().lower()
        # 后半句是防御：即便有人把 ``production`` 误加进 ``_DEV_ENVS``，生产也仍然严格。
        if env in _DEV_ENVS and env not in _PRODUCTION_ENVS:
            return self
        key = (self.secret_key or "").strip()
        if key.lower() not in _WEAK_SECRET_KEYS and len(key) >= _MIN_SECRET_KEY_LENGTH:
            return self
        raise ValueError(
            f"SECRET_KEY 不安全：APP_ENV={env or '(未配置)'} 时必须配置至少 "
            f"{_MIN_SECRET_KEY_LENGTH} 字符的随机密钥（如 `openssl rand -hex 32`），"
            "且不得沿用 .env.example 的占位值，否则 JWT 可被伪造。"
            f"本地开发请显式设置 APP_ENV={'/'.join(sorted(_DEV_ENVS))} 之一。"
        )

    @property
    def APP_DESCRIPTION(self) -> str:
        """``app_description`` 的大写别名（兼容旧配置名）。"""
        return self.app_description

    @property
    def DEBUG(self) -> bool:
        """``debug`` 的大写别名（兼容旧配置名）。"""
        return self.debug

    @property
    def weaviate_url(self) -> str:
        """拼接 Weaviate HTTP 端点。"""
        return f"{self.weaviate_scheme}://{self.weaviate_host}:{self.weaviate_port}"

    @property
    def mcp_runner_command_whitelist_set(self) -> frozenset[str]:
        """MCP Runner 命令白名单集合（逗号分隔字符串转 frozenset）。"""
        return frozenset(c.strip() for c in self.mcp_runner_command_whitelist.split(",") if c.strip())

    @property
    def mcp_runner_npx_package_whitelist_set(self) -> frozenset[str]:
        """MCP Runner npx 包白名单；空配置回落官方默认包列表。"""
        from miles_exec.mcp.spec import parse_npx_package_whitelist

        return parse_npx_package_whitelist(self.mcp_runner_npx_package_whitelist)


@lru_cache
def get_settings() -> Settings:
    """进程级缓存的 ``Settings`` 单例；同时兜底注入 ``LITELLM_LOG`` 环境变量。"""
    settings = Settings()
    os.environ.setdefault("LITELLM_LOG", settings.litellm_log.upper())
    return settings
