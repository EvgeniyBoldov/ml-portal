from __future__ import annotations
from functools import lru_cache
from pydantic_settings import BaseSettings
from pydantic import BaseModel, Field, SecretStr, HttpUrl, ConfigDict, field_validator, ValidationInfo


class A2AResultRoute(BaseModel):
    url: HttpUrl
    token: SecretStr

    @field_validator("url")
    @classmethod
    def validate_url(cls, url: HttpUrl) -> HttpUrl:
        if url.scheme != "https" or url.username is not None or url.password is not None or url.fragment:
            raise ValueError("A2A result URL must use HTTPS without credentials or a fragment")
        return url

    @field_validator("token")
    @classmethod
    def validate_token(cls, token: SecretStr) -> SecretStr:
        if not token.get_secret_value() or any(char.isspace() for char in token.get_secret_value()):
            raise ValueError("A2A result token must be nonempty and contain no whitespace")
        return token


class Settings(BaseSettings):
    ASSIGNMENT_CONNECTOR_TOKENS: dict[str, SecretStr] = Field(default_factory=dict)
    ASSIGNMENT_REPLY_ROUTES: dict[str, list[str]] = Field(default_factory=dict)
    A2A_RESULT_ROUTES: dict[str, A2AResultRoute] = Field(default_factory=dict)
    A2A_ALLOW_UNMATCHED_USER_FALLBACK: bool = False
    A2A_CONFIRMATION_TTL_SECONDS: int = Field(default=1800, ge=60, le=86400)
    A2A_INPUT_TTL_SECONDS: int = Field(default=1800, ge=60, le=86400)
    DURABLE_RUNTIME_ENABLED: bool = False
    DURABLE_RUNTIME_LEASE_SECONDS: int = Field(default=900, ge=60, le=86400)
    # Environment
    # Default to the locked-down mode. Local development must opt in explicitly.
    ENV: str = Field(default="production")
    DEBUG: bool = Field(default=False)
    DASHBOARD_HEALTH_STALE_SECONDS: int = Field(default=3600, ge=60)
    DASHBOARD_STALLED_DOCUMENT_SECONDS: int = Field(default=3600, ge=60)
    DASHBOARD_REPEATED_ERROR_THRESHOLD: int = Field(default=3, ge=2)

    MEMORY_SEARCH_BACKEND: str = Field(default="hipporag", pattern="^(hipporag|legacy)$")
    HIPPO_WORKER_URL: str = Field(default="http://hipporag:8080")
    HIPPO_CALLBACK_URL: str = Field(default="http://api:8000/api/v1/internal/hipporag")
    SHADOW_INVOCATION_LEASE_SECONDS: int = Field(default=3600, ge=60, le=86400)
    HIPPO_OPERATION_LEASE_SECONDS: int = Field(default=60, ge=60, le=3600)
    HIPPO_OPERATION_MAX_ATTEMPTS: int = Field(default=4, ge=1, le=20)
    HIPPO_OPERATION_RETRY_DELAY_SECONDS: int = Field(default=60, ge=1, le=3600)
    HIPPO_PROGRESS_POLL_SECONDS: float = Field(default=1.0, ge=0.2, le=30)
    HIPPO_TIMEOUT_SECONDS: int = Field(default=1800, ge=30, le=3600)
    DOCLING_URL: str = Field(default="http://docling:5001")
    DOCLING_TIMEOUT_SECONDS: int = Field(default=180, ge=5, le=900)
    DOCLING_MAX_RESPONSE_BYTES: int = Field(default=32 * 1024 * 1024, gt=0)
    DOCUMENT_EXTRACT_MAX_CHARS: int = Field(default=2_000_000, gt=0)
    DOCUMENT_EXTRACT_MAX_PAGES: int = Field(default=1_000, gt=0)
    DOCUMENT_EXTRACT_MAX_ARCHIVE_ENTRIES: int = Field(default=4_000, gt=0)
    DOCUMENT_EXTRACT_MAX_EXPANDED_BYTES: int = Field(default=256 * 1024 * 1024, gt=0)

    # Database
    DATABASE_URL: str = Field(default="postgresql://ml_portal:ml_portal_password@postgres:5432/ml_portal")
    ASYNC_DB_URL: str = Field(default="postgresql+asyncpg://ml_portal:ml_portal_password@postgres:5432/ml_portal")
    TOOL_RESULTS_DB_URL: str = Field(default="postgresql+asyncpg://tool_results:tool_results_password@postgres-tool-results:5432/tool_results")
    TOOL_RESULTS_RETENTION_DAYS: int = Field(default=7, ge=1, le=30)
    TOOL_RESULTS_MAX_PAYLOAD_BYTES: int = Field(default=33554432, ge=1024)
    TOOL_RESULTS_INLINE_CONTEXT_CHARS: int = Field(default=2500, ge=256, le=16000)
    TOOL_RESULTS_QUERY_CONTEXT_CHARS: int = Field(default=3000, ge=256, le=12000)
    TOOL_RESULTS_SQL_TIMEOUT_SECONDS: int = Field(default=10, ge=1, le=60)
    TOOL_RESULTS_CONTEXT_TOKENS: int = Field(default=1200, ge=128, le=8192)
    TOOL_RESULTS_SQL_MAX_ROWS: int = Field(default=100000, ge=1, le=1000000)
    TOOL_RESULTS_LINEAGE_MAX_NODES: int = Field(default=256, ge=51, le=2048)
    TOOL_RESULTS_LINEAGE_MAX_DEPTH: int = Field(default=64, ge=1, le=256)
    TOOL_RESULTS_READ_MAX_ROWS: int = Field(default=100, ge=1, le=1000)
    TOOL_RESULTS_LOAD_MAX_PAGES: int = Field(default=20, ge=1, le=100)
    TOOL_RESULTS_LOAD_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=120)

    # Redis
    REDIS_URL: str = Field(default="redis://localhost:6379/0")
    CHAT_RUNTIME_START_FAILURE_NOTIFY_TIMEOUT_SECONDS: float = Field(default=1.0, ge=0.1, le=10.0)

    # JWT - Asymmetric (RSA) for production, symmetric (HS256) for dev
    JWT_SECRET: str = Field(default="change-me-in-production", description="Symmetric secret for HS256 (dev only)")
    JWT_ALGORITHM: str = Field(default="HS256", description="HS256 for dev, RS256 for production")
    JWT_PRIVATE_KEY: str | None = Field(default=None, description="RSA private key (PEM format) for RS256")
    JWT_PUBLIC_KEY: str | None = Field(default=None, description="RSA public key (PEM format) for RS256")
    JWT_ISSUER: str = Field(default="urn:ml-portal")
    JWT_AUDIENCE: str = Field(default="urn:ml-portal:api")
    JWT_ACCESS_TTL_MINUTES: int = Field(default=15)
    JWT_REFRESH_TTL_DAYS: int = Field(default=30)
    JWT_JWKS_JSON: str | None = Field(default=None, description="Optional JWKS JSON string for key discovery")
    JWT_KID: str | None = Field(default=None, description="Key ID for key rotation")

    # Authentication
    PAT_ENABLED: bool = Field(default=True)
    PASSWORD_MIN_LENGTH: int = Field(default=10)
    PASSWORD_REQUIRE_UPPERCASE: bool = Field(default=True)
    PASSWORD_REQUIRE_LOWERCASE: bool = Field(default=True)
    PASSWORD_REQUIRE_DIGITS: bool = Field(default=True)
    PASSWORD_REQUIRE_SPECIAL: bool = Field(default=False)
    PASSWORD_PEPPER: str | None = Field(default=None)

    # LDAP Authentication
    AUTH_LDAP_ENABLED: bool = Field(default=False, description="Enable LDAP authentication")
    AUTH_LDAP_SERVER_URI: str | None = Field(default=None, description="LDAP server URI, e.g. ldap://1.1.1.1:389")
    AUTH_LDAP_BIND_DN: str | None = Field(default=None, description="Service account DN for LDAP bind")
    AUTH_LDAP_BIND_PASSWORD: str | None = Field(default=None, description="Service account password")
    AUTH_LDAP_USER_SEARCH_BASEDN: str | None = Field(default=None, description="Base DN for user search")
    AUTH_LDAP_GROUP_SEARCH_BASEDN: str | None = Field(default=None, description="Base DN for group search")
    AUTH_LDAP_USER_SEARCH_FILTER: str = Field(default="(&(objectClass=user)(sAMAccountName={login}))", description="Filter template for user search")
    AUTH_LDAP_USER_LOGIN_ATTR: str = Field(default="sAMAccountName", description="Attribute used as login")
    AUTH_LDAP_USER_EMAIL_ATTR: str = Field(default="mail", description="Attribute for email")
    AUTH_LDAP_USER_DISPLAY_NAME_ATTR: str = Field(default="displayName", description="Attribute for full name")
    AUTH_LDAP_GROUP_MEMBER_ATTR: str = Field(default="memberOf", description="Attribute containing user groups")
    AUTH_LDAP_USE_TLS: bool = Field(default=False, description="Enable StartTLS (not ldaps://)")
    AUTH_LDAP_TLS_CA_FILE: str | None = Field(default=None, description="CA certificate file for TLS")
    AUTH_LDAP_TLS_VERIFY: bool = Field(default=True, description="Verify TLS certificate")
    AUTH_LDAP_REFERRALS: bool = Field(default=False, description="Follow LDAP referrals (disable for AD)")
    AUTH_LDAP_TIMEOUT_SECONDS: int = Field(default=5, description="LDAP connection timeout")
    AUTH_LDAP_DEFAULT_TENANT_SLUG: str = Field(default="default", description="Default tenant for new LDAP users")
    AUTH_LDAP_DEFAULT_ROLE: str = Field(default="reader", description="Default role for new LDAP users")
    AUTH_LDAP_AUTO_CREATE_USERS: bool = Field(default=True, description="Auto-create users on first LDAP login")
    AUTH_LDAP_UPDATE_PROFILE_ON_LOGIN: bool = Field(default=True, description="Update email/full_name/groups on each login")
    AUTH_LDAP_SYNC_ENABLED: bool = Field(default=True, description="Enable daily LDAP sync task")
    AUTH_LDAP_SYNC_CRON: str = Field(default="30 3 * * *", description="Cron schedule for LDAP sync (default 03:30 UTC)")

    # LLM runtime connection is resolved from model registry + connector credentials.
    LLM_TIMEOUT: int = Field(default=30, description="Request timeout in seconds")
    CHAT_TITLE_MODEL: str | None = Field(
        default=None,
        description="Optional dedicated model alias for background chat-title generation.",
    )
    CHAT_TITLE_REASONING_EFFORT: str | None = Field(default="low")
    CHAT_CONTEXT_TERM_BINDING_TTL_DAYS: int = Field(default=90, ge=1)
    CHAT_CONTEXT_TASK_RESULT_TTL_DAYS: int = Field(default=30, ge=1)
    CHAT_CONTEXT_BLOCKED_LOOP_TTL_DAYS: int = Field(default=30, ge=1)
    CHAT_CONTEXT_TERM_BINDING_LIMIT: int = Field(default=20, ge=1, le=100)
    CHAT_CONTEXT_ARTIFACT_LIMIT: int = Field(default=50, ge=1, le=100)
    CHAT_CONTEXT_OPEN_LOOP_LIMIT: int = Field(default=5, ge=1, le=20)
    CHAT_CONTEXT_DECISION_LIMIT: int = Field(default=10, ge=1, le=50)
    CHAT_CONTEXT_TASK_RESULT_LIMIT: int = Field(default=20, ge=1, le=100)
    CHAT_CONTEXT_PRIOR_RESULT_RUN_LIMIT: int = Field(default=10, ge=1, le=20)
    CHAT_CONTEXT_PRIOR_RESULT_LIMIT: int = Field(default=30, ge=1, le=50)
    CHAT_CONTEXT_HISTORY_LIMIT: int = Field(default=12, ge=1, le=50)
    CHAT_CONTEXT_COMPACTION_DISPATCH_LIMIT: int = Field(default=32, ge=1)
    CHAT_FILE_READ_MAX_CHARS: int = Field(default=32_000, ge=1)
    CHAT_FILE_READ_MAX_BYTES: int = Field(default=8 * 1024 * 1024, ge=1)
    CHAT_FILE_EXTRACTION_VERSION: int = Field(default=1, ge=1)
    CHAT_ATTACHMENT_RETENTION_DAYS: int = Field(default=30, ge=1)
    FILE_DATA_MAX_BYTES: int = Field(default=50 * 1024 * 1024, ge=1)
    FILE_DATA_MAX_CHARS: int = Field(default=500_000, ge=1, le=500_000)
    FILE_DATA_CHUNK_CHARS: int = Field(default=2000, ge=128)
    FILE_DATA_CHUNK_OVERLAP: int = Field(default=200, ge=0)
    FILE_DATA_INDEX_TTL_SECONDS: int = Field(default=86400, ge=60)
    SYNTHESIS_MAX_FILES: int = Field(default=8, ge=1)
    ROOT_CONTEXT_MAX_TOOL_CALLS: int = Field(default=6, ge=1)
    LLM_SCHEMA_REPAIR_MAX_ERRORS: int = Field(default=12, ge=1, le=100)
    CHAT_HISTORY_PAGE_LIMIT: int = Field(default=20, ge=1, le=100)
    CHAT_HISTORY_MESSAGE_MAX_CHARS: int = Field(default=4000, ge=1)
    
    # Embedding runtime behavior flags.
    EMB_OFFLINE: bool = Field(default=True, description="Disallow network downloads for embedding models")
    EMB_CACHE_DIR: str = Field(default="/tmp/sentence_transformers")
    EMB_INPUT_TOKEN_RESERVE: int = Field(default=16, ge=4)
    EMB_REQUEST_BATCH_SIZE: int = Field(default=32, ge=1, le=1000)
    
    # Reranker transport fallback; the selected registry model takes precedence.
    RERANK_SERVICE_URL: str = Field(default="http://rerank:8002", description="Reranker service URL")
    RERANK_MODEL: str = Field(default="cross-encoder/ms-marco-MiniLM-L-6-v2", description="Reranker model name")
    RERANK_ENABLED: bool = Field(default=True, description="Enable reranker service")
    
    # ASR / Speech-to-Text (local service, future)
    ASR_SERVICE_URL: str = Field(default="http://whisper:8004", description="ASR service URL")
    ASR_ENABLED: bool = Field(default=False, description="Enable ASR service")
    
    # HTTP
    HTTP_TIMEOUT_SECONDS: int = Field(default=30)
    RUNTIME_FINALIZATION_TIMEOUT_SECONDS: int = Field(default=60, ge=1, le=300)
    HTTP_MAX_RETRIES: int = Field(default=2)
    TIMEOUT_SECONDS: int = Field(default=30)
    PREFLIGHT_TIMEOUT_SECONDS: int = Field(
        default=60,
        ge=1,
        description="Maximum wall time for resolving one agent's runtime capabilities",
    )
    SANDBOX_SSE_HEARTBEAT_SECONDS: int = Field(default=15, ge=1)
    DB_SLOW_QUERY_LOG_ENABLED: bool = Field(default=True)
    DB_SLOW_QUERY_THRESHOLD_MS: int = Field(default=500)
    DB_SLOW_QUERY_TEXT_MAX_LEN: int = Field(default=1200)
    GLOBAL_RATE_LIMIT_ENABLED: bool = Field(default=True)
    GLOBAL_RATE_LIMIT_RPM: int = Field(default=240)
    GLOBAL_RATE_LIMIT_RPH: int = Field(default=2400)

    # Circuit Breaker
    CB_LLM_FAILURES_THRESHOLD: int = Field(default=5)
    CB_LLM_OPEN_TIMEOUT_SECONDS: float = Field(default=30.0)
    CB_LLM_HALF_OPEN_MAX_CALLS: int = Field(default=1)
    CB_EMB_FAILURES_THRESHOLD: int = Field(default=5)
    CB_EMB_OPEN_TIMEOUT_SECONDS: float = Field(default=30.0)
    CB_EMB_HALF_OPEN_MAX_CALLS: int = Field(default=1)

    # S3/MinIO
    S3_ENDPOINT: str = Field(default="http://minio:9000")
    S3_PUBLIC_ENDPOINT: str | None = Field(default=None, description="Public S3 endpoint for presigned URLs (e.g. https://files.localhost:8443). If not set, S3_ENDPOINT is used.")
    S3_ACCESS_KEY: str = Field(default="minioadmin")
    S3_SECRET_KEY: str = Field(default="minioadmin123")
    S3_SECURE: bool = Field(default=False)
    S3_BUCKET_RAG: str = Field(default="rag")
    S3_BUCKET_ARTIFACTS: str = Field(default="artifacts")
    S3_BUCKET_CHAT_UPLOADS: str = Field(default="chat-uploads")
    SAVE_EMB_TO_S3: bool = Field(default=False)
    UPLOAD_MAX_BYTES: int = Field(default=100 * 1024 * 1024, gt=0)
    UPLOAD_ALLOWED_MIME: str = Field(default="application/pdf,image/png,image/jpeg,application/octet-stream")

    # Qdrant
    MULTI_EMBEDDING_RRF_K: int = Field(default=60, ge=1)
    QDRANT_URL: str = Field(default="http://localhost:6333")

    # Model Registry
    MODELS_ROOT: str = Field(default="/models_llm", description="Path to models directory")

    # Idempotency
    IDEMPOTENCY_ENABLED: bool = Field(default=True)
    IDEMP_TTL_HOURS: int = Field(default=24)
    IDEMPOTENCY_MAX_BYTES: int = Field(default=1_048_576)

    # Celery
    CELERY_BROKER_URL: str = Field(default="redis://localhost:6379/0")
    CELERY_RESULT_BACKEND: str = Field(default="redis://localhost:6379/1")
    BEAT: int = Field(default=0)

    # CORS
    CORS_ALLOW_ORIGINS: str = Field(default="*")

    # Observability
    LOG_LEVEL: str = Field(default="INFO")
    LOG_FORMAT: str = Field(default="json")
    PROMETHEUS_ENABLED: bool = Field(default=True)
    METRICS_PORT: int = Field(default=9090)

    # Credentials encryption
    CREDENTIALS_MASTER_KEY: str | None = Field(
        default=None, 
        description="Master key for encrypting tool credentials. Required in production."
    )
    CONFIRMATION_SECRET: str | None = Field(
        default=None,
        description="Secret for operation confirmation tokens",
    )
    CONFIRMATION_TTL_SECONDS: int = Field(
        default=300,
        description="TTL for operation confirmation tokens in seconds",
    )

    # MCP Credential Broker (ephemeral access token for secret resolution)
    MCP_CREDENTIAL_BROKER_ENABLED: bool = Field(
        default=False,
        description="Local-development override only; broker delivery is enforced in every non-local environment",
    )
    MCP_CREDENTIAL_BROKER_REQUIRED: bool = Field(
        default=False,
        description="Require broker-issued credential_access in local development; always required outside local development",
    )
    MCP_ALLOW_RAW_CREDENTIAL_FALLBACK: bool = Field(
        default=False,
        description="Allow legacy raw credential delivery only in local development",
    )
    MCP_SESSION_TTL_S: int = Field(
        default=300,
        description="TTL for cached MCP session IDs in seconds",
    )
    MCP_CREDENTIAL_TOKEN_TTL_SECONDS: int = Field(
        default=90,
        description="TTL for MCP credential access tokens in seconds",
    )
    MCP_CREDENTIAL_BROKER_AUDIENCE: str = Field(
        default="urn:ml-portal:mcp-credential-broker",
        description="JWT audience for MCP credential broker tokens",
    )
    MCP_CREDENTIAL_BROKER_BASE_URL: str = Field(
        default="http://api:8000",
        description="Base URL that MCP servers use to call credential broker resolve endpoint",
    )
    MCP_CREDENTIAL_BROKER_RESOLVE_PATH: str = Field(
        default="/api/v1/internal/mcp/credentials/resolve",
        description="Path to credential broker resolve endpoint",
    )
    MCP_HTTP_VERIFY_SSL: bool = Field(
        default=True,
        description="Verify TLS certificates for outbound MCP HTTP requests",
    )
    MCP_HTTP_CA_BUNDLE: str | None = Field(
        default=None,
        description="Optional CA bundle path for outbound MCP HTTP requests",
    )

    RUNTIME_RBAC_ALLOW_UNDEFINED: bool = Field(
        default=False,
        description="Test mode: allow undefined tools/collections by default",
    )
    COLLECTION_SCHEMA_STALE_HOURS: int = Field(
        default=24,
        description="How old discovered collection schema can be before runtime marks it stale",
    )
    
    model_config = ConfigDict(
        env_file=".env",
        case_sensitive=False,
        validate_default=True,
    )

    @field_validator("JWT_SECRET")
    @classmethod
    def validate_jwt_secret(cls, v: str, info: ValidationInfo) -> str:
        """Reject development JWT secrets outside explicit local mode."""
        env = info.data.get("ENV", "local")
        if env != "local" and v == "change-me-in-production":
            raise ValueError("JWT_SECRET must be set in non-local environments")
        if env != "local" and len(v) < 32:
            raise ValueError("JWT_SECRET must contain at least 32 characters outside local mode")
        return v

    @field_validator("DEBUG")
    @classmethod
    def validate_debug_mode(cls, value: bool, info: ValidationInfo) -> bool:
        """Prevent an omitted production DEBUG setting from enabling debug mode."""
        if info.data.get("ENV") == "production" and value:
            raise ValueError("DEBUG must be false when ENV=production")
        return value

    @field_validator("S3_SECRET_KEY")
    @classmethod
    def validate_s3_secret(cls, v: str, info: ValidationInfo) -> str:
        """Ensure S3 secret is not default in production"""
        env = info.data.get("ENV", "local")
        if env != "local" and v == "minioadmin":
            raise ValueError("S3_SECRET_KEY must be set in non-local environments")
        return v

    @field_validator("CONFIRMATION_SECRET")
    @classmethod
    def validate_confirmation_secret(cls, v: str | None, info: ValidationInfo) -> str | None:
        env = str(info.data.get("ENV", "local") or "local").strip().lower()
        strict_envs = {"production", "prod", "staging"}
        secret = str(v or "").strip()
        if env in strict_envs and not secret:
            raise ValueError("CONFIRMATION_SECRET must be set in production-like environments")
        return secret or None


@lru_cache()
def get_settings() -> Settings:
    return Settings()


_LOCAL_ENVIRONMENTS = frozenset({"local", "development", "dev"})


def mcp_credential_broker_enabled(settings: Settings | None = None) -> bool:
    """Enable broker delivery outside local development or whenever it is required."""
    settings = settings or get_settings()
    environment = str(getattr(settings, "ENV", "production") or "production").strip().lower()
    if environment not in _LOCAL_ENVIRONMENTS:
        return True
    # A local configuration that requires broker credentials must not decrypt
    # credentials in runtime and then fail later because the broker toggle was
    # omitted. Required therefore implies enabled in every environment.
    return bool(
        getattr(settings, "MCP_CREDENTIAL_BROKER_ENABLED", False)
        or getattr(settings, "MCP_CREDENTIAL_BROKER_REQUIRED", False)
    )


def mcp_credential_broker_required(settings: Settings | None = None) -> bool:
    """Raw MCP credential delivery is never a production fallback."""
    settings = settings or get_settings()
    environment = str(getattr(settings, "ENV", "production") or "production").strip().lower()
    if environment not in _LOCAL_ENVIRONMENTS:
        return True
    return bool(getattr(settings, "MCP_CREDENTIAL_BROKER_REQUIRED", False))


def mcp_raw_credential_fallback_allowed(settings: Settings | None = None) -> bool:
    """Permit legacy raw credentials only when explicitly enabled in local dev."""
    settings = settings or get_settings()
    environment = str(getattr(settings, "ENV", "production") or "production").strip().lower()
    return environment in _LOCAL_ENVIRONMENTS and bool(
        getattr(settings, "MCP_ALLOW_RAW_CREDENTIAL_FALLBACK", False)
    )


def is_local() -> bool:
    """Check if running in local development environment"""
    return get_settings().ENV in {"local", "development"}
