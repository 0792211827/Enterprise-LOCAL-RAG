import os
import warnings
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).parent.parent  # <repo>/backend, or /app inside the image
REPO_ROOT = BACKEND_ROOT.parent

# Later entries win. Covers being launched from the repo root, from backend/, and
# from the container (where compose injects the vars directly and no file exists).
# Missing paths are skipped.
ENV_FILES = [".env", str(REPO_ROOT / ".env"), str(BACKEND_ROOT / ".env")]


class BaseConfigSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        extra="ignore",
        frozen=True,
        env_nested_delimiter="__",
        case_sensitive=False,
    )


class EmbeddingSettings(BaseConfigSettings):
    """Local-first embedding model configuration.

    Provider-driven so switching between local HuggingFace, Ollama, or an
    OpenAI-compatible endpoint never requires source changes. Defaults are
    fully local with no external API key.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="EMBEDDING__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    provider: str = "huggingface"  # huggingface | ollama | openai-compatible
    model: str = "BAAI/bge-m3"
    dimension: int = 1024
    endpoint: str = "http://localhost:11434"  # used by ollama / openai-compatible
    api_key: str = ""  # optional; only for authenticated local endpoints
    device: str = ""  # "", "cpu", "cuda", "mps"; empty = auto-detect
    normalize: bool = True
    query_prompt: str = ""  # optional instruction prefix for queries
    passage_prompt: str = ""  # optional instruction prefix for passages


class LLMSettings(BaseConfigSettings):
    """Local-first text-generation (LLM) configuration."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="LLM__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    provider: str = "ollama"  # ollama | openai-compatible
    endpoint: str = "http://localhost:11434"
    model: str = "llama3.2:1b"
    api_key: str = ""  # optional; only for authenticated local endpoints
    timeout: int = 300
    # Sent as max_tokens on OpenAI-compatible endpoints, whose server-side
    # default can be tiny (TGI) and silently truncate answers. Not used by Ollama.
    max_tokens: int = Field(default=1024, ge=1)
    # How the agent's structured calls (guardrail, grading, query rewrite) ask an
    # OpenAI-compatible server for JSON. Not used by Ollama's native API.
    # json_schema has the server enforce the schema and was reliable on Ollama
    # /v1 and llama.cpp; json_mode does not send the schema (rewrites failed);
    # function_calling needs tool support the server may lack (llama.cpp needs --jinja).
    structured_output_method: Literal["json_schema", "json_mode", "function_calling"] = "json_schema"
    # Comma-separated hosts (or host:port) that Application endpoints and the
    # provider test / model-listing actions may call. Empty allows any host.
    allowed_endpoint_hosts: str = ""

    @property
    def allowed_endpoint_host_list(self) -> List[str]:
        return [host.lower() for host in split_csv(self.allowed_endpoint_hosts)]


class VLMSettings(BaseConfigSettings):
    """Optional Vision-Language Model configuration (off by default)."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="VLM__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    enabled: bool = False
    provider: str = "ollama"  # ollama | openai-compatible
    endpoint: str = "http://localhost:11434"
    model: str = "qwen2.5-vl"
    api_key: str = ""


class IngestionSettings(BaseConfigSettings):
    """The shared upload path: size cap and the on-disk upload area."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="INGESTION__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # Uploads above this are refused with 413 before anything is stored.
    max_upload_mb: int = Field(default=50, ge=1)
    # Where uploaded binaries are kept for parsing; empty means <system temp>/rag-uploads.
    upload_dir: str = ""
    # Age after which `make uploads-cleanup` removes stale files; 0 = off.
    # Nothing is ever removed automatically.
    upload_retention_days: int = Field(default=0, ge=0)
    # How many Documents are ingested at the same time in this process; the rest wait their turn as queued.
    concurrency: int = Field(default=2, ge=1)
    # A Document still being ingested after this long becomes a failed Document with that reason; 0 = no limit.
    document_timeout_seconds: int = Field(default=900, ge=0)
    # Images described by the vision model per Document; the rest are counted as a warning on the Document.
    max_images_per_document: int = Field(default=200, ge=1)
    # An image with both sides shorter than this many pixels is an icon, and is not described.
    min_image_px: int = Field(default=100, ge=1)
    # Hosts a URL Document may be fetched from, comma-separated: `docs.example.com`, `*.example.com` (subdomains),
    # optionally with a port (`wiki.internal:8443`). Empty = fetching URLs is refused. Loopback, link-local and cloud
    # metadata addresses are reached only by a host listed exactly (a wildcard never reaches them).
    url_allowed_hosts: str = ""

    @property
    def url_allowed_host_values(self) -> List[str]:
        return [host.lower() for host in split_csv(self.url_allowed_hosts)]


class ConnectorSettings(BaseConfigSettings):
    """The Connector job, which mirrors a source folder into one Knowledge Base (off until a mount root is set)."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="CONNECTOR__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # Where mounted folders live. A mounted-path Connector must point at or below this directory, whatever an admin
    # types, so the job can never be aimed at the rest of the server's file system. Empty = mounted paths are refused.
    mount_root: str = ""
    # A run that began less than this long ago blocks another run of the same Connector (a crashed run's lock expires).
    lock_minutes: int = Field(default=360, ge=1)
    # Hosts an S3 Connector may connect to, comma-separated (`minio.internal` any port, or `minio.internal:9000`).
    # Empty = any host the admin names, as for inference endpoints. Nothing else is ever contacted.
    allowed_s3_hosts: str = ""

    @property
    def allowed_s3_host_values(self) -> List[str]:
        return split_csv(self.allowed_s3_hosts)


class RerankSettings(BaseConfigSettings):
    """Optional reranking Inference endpoint (off by default).

    Speaks the common rerank shape (Cohere, Jina, vLLM ``/v1/rerank``): POST
    ``{"model", "query", "documents"}``, answered with
    ``{"results": [{"index", "relevance_score"}]}``.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="RERANK__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    enabled: bool = False
    endpoint: str = ""  # the full rerank URL, e.g. http://reranker:8000/v1/rerank
    model: str = ""
    api_key: str = ""  # optional; only for authenticated local endpoints
    # How many fused candidates are reranked before the cut to the requested count.
    candidates: int = Field(default=30, ge=1, le=200)
    # Seconds to wait before giving up and keeping the original order.
    timeout: float = Field(default=5.0, gt=0)


class RetrievalSettings(BaseConfigSettings):
    """How passages are found for a new Application. Server-controlled: admins cannot change it in the UI or API."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="RETRIEVAL__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    mode: Literal["hybrid", "bm25", "vector"] = "hybrid"
    top_k: int = Field(default=8, ge=1, le=100)
    score_threshold: Optional[float] = None


class PDFParserSettings(BaseConfigSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="PDF_PARSER__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    max_pages: int = 30
    max_file_size_mb: int = 20
    do_ocr: bool = False
    do_table_structure: bool = True


class ChunkingSettings(BaseConfigSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="CHUNKING__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    chunk_size: int = 600  # Target words per chunk
    overlap_size: int = 100  # Words to overlap between chunks
    min_chunk_size: int = 100  # Minimum words for a valid chunk
    section_based: bool = True  # Use section-based chunking when available


class OpenSearchSettings(BaseConfigSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="OPENSEARCH__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    host: str = "http://localhost:9200"
    index_name: str = "rag-documents"
    chunk_index_suffix: str = "chunks"  # Creates single hybrid index: {index_name}-{suffix}
    max_text_size: int = 1000000

    # Vector search settings
    # Deprecated: EMBEDDING__DIMENSION is the single source of truth for the
    # chunk index mapping. Setting this to a different value only warns.
    vector_dimension: Optional[int] = None
    vector_space_type: str = "cosinesimil"  # cosinesimil, l2, innerproduct

    # Hybrid search settings
    rrf_pipeline_name: str = "hybrid-rrf-pipeline"
    hybrid_search_size_multiplier: int = 2  # Get k*multiplier for better recall


class RedisSettings(BaseConfigSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="REDIS__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    host: str = "localhost"
    port: int = 6379
    password: str = ""
    db: int = 0
    decode_responses: bool = True
    socket_timeout: int = 30
    socket_connect_timeout: int = 30

    # Cache settings
    ttl_hours: int = 6  # Cache TTL in hours


def split_csv(value: str) -> List[str]:
    """Split a comma-separated setting into trimmed, non-empty items."""
    return [item.strip() for item in value.split(",") if item.strip()]


class AuthSettings(BaseConfigSettings):
    """Identity intake from the host application's SSO.

    The platform never issues sessions or stores passwords: it accepts an
    identity asserted by the buyer's IdP (a signed JWT) or by an authenticating
    reverse proxy (trusted headers). ``disabled`` -- the default -- keeps the
    API open exactly as before.

    List-valued settings are comma-separated strings, e.g. ``RS256,ES256``.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="AUTH__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    mode: Literal["disabled", "jwt", "trusted_header"] = "disabled"

    # jwt mode: validate against the IdP's JWKS, or a static PEM when air-gapped.
    jwks_url: str = ""
    public_key_path: str = ""
    issuer: str = ""
    audience: str = ""
    algorithms: str = "RS256,ES256"
    leeway_seconds: int = 30
    jwks_cache_seconds: int = 600

    # Claim mapping (both modes). Dotted paths reach nested claims, e.g.
    # realm_access.roles for Keycloak.
    subject_claim: str = "sub"
    roles_claim: str = "roles"
    groups_claim: str = "groups"
    admin_roles: str = "rag-admin"
    query_roles: str = "rag-user"
    auditor_roles: str = "rag-auditor"
    admin_can_read_audit: bool = True

    # trusted_header mode: only honoured from these proxy addresses.
    trusted_header_subject: str = "X-Forwarded-User"
    trusted_header_groups: str = "X-Forwarded-Groups"
    trusted_header_roles: str = "X-Forwarded-Roles"
    trusted_header_separator: str = ","
    # Also governs which peers may set X-Forwarded-For for client IP capture.
    trusted_proxy_cidrs: str = ""

    # /v1/chat/completions: a host app authenticating with its application API
    # key may forward its end user's identity here (a JWT in jwt mode), so
    # retrieval runs with that user's permissions.
    user_token_header: str = "X-User-Authorization"

    # Knowledge-base permissions (apply only when mode is not disabled).
    # deny: a knowledge base is retrievable only through a matching grant.
    # allow: knowledge bases with no grants at all stay readable by any querier
    #        -- a migration aid while grants are being set up.
    ungranted_kb_access: Literal["deny", "allow"] = "deny"
    # Whether admins retrieve from every knowledge base regardless of grants.
    admin_bypass_retrieval: bool = False

    @property
    def algorithm_list(self) -> List[str]:
        return split_csv(self.algorithms)

    @property
    def admin_role_values(self) -> List[str]:
        return split_csv(self.admin_roles)

    @property
    def query_role_values(self) -> List[str]:
        return split_csv(self.query_roles)

    @property
    def auditor_role_values(self) -> List[str]:
        return split_csv(self.auditor_roles)

    @property
    def trusted_proxy_list(self) -> List[str]:
        return split_csv(self.trusted_proxy_cidrs)


class ApiKeySettings(BaseConfigSettings):
    """Per-application API keys on the OpenAI-compatible endpoint."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="API_KEYS__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # false (default): keys are issued and usage is recorded, but requests
    # without a valid key are still served, as before.
    enforce: bool = False


class AuditSettings(BaseConfigSettings):
    """Structured audit trail of queries and admin changes (off by default).

    This is the record a compliance team queries and
    exports -- who asked what, what was retrieved, what was answered -- kept in
    the platform's own PostgreSQL.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="AUDIT__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # off:      nothing is recorded (as before).
    # metadata: actor, request, knowledge-base decision, retrieved chunk IDs and
    #           SHA-256 digests of the query and answer -- but no text.
    # full:     metadata plus the query and answer text.
    level: Literal["off", "metadata", "full"] = "off"
    # When an audit row cannot be written. log: log an error and still answer.
    # deny: refuse the answer with 503 (a stream can only fail its last event).
    fail_mode: Literal["log", "deny"] = "log"
    # Age after which `make audit-purge` deletes events; 0 keeps them forever.
    # Nothing is ever purged automatically.
    retention_days: int = Field(default=0, ge=0)


class OtelSettings(BaseConfigSettings):
    """Telemetry: metrics and traces exported over OTLP/HTTP to a self-hosted collector (off by default).

    Telemetry never carries prompt, answer or Document text, nor who asked (ADR-0006), and fails open: a collector
    that is down or slow never slows, blocks or fails a request.
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="OTEL__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    enabled: bool = False
    endpoint: str = "http://localhost:4318"  # the collector's OTLP/HTTP address
    service_name: str = "rag-api"
    # Share of traces kept; metrics are never sampled.
    trace_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    # Seconds one export may take before its batch is dropped.
    export_timeout: float = Field(default=5.0, gt=0)
    # Spans waiting to be exported; beyond this new ones are dropped, so an outage cannot exhaust memory.
    queue_size: int = Field(default=2048, ge=1)


class ChatSettings(BaseConfigSettings):
    """Employee chat: retention, follow-up history, privacy, per-user rate limits and Document Attachments."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="CHAT__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # Days after a Conversation's last message that it is purged, with everything attached; 0 keeps forever.
    retention_days: int = Field(default=90, ge=0)
    # The most earlier messages of a Conversation a follow-up is given; the Application's Context budget decides how
    # many of those (newest first) actually fit. 0 turns history off: every question stands alone.
    history_messages: int = Field(default=50, ge=0)

    # Per-user limits, so one employee cannot starve the shared GPUs. 0 turns a limit off. They live in Redis
    # (shared by every API worker); if Redis is unreachable each worker keeps its own in-memory count instead,
    # so the limits still hold per worker rather than disappearing.
    rate_limit_per_minute: int = Field(default=30, ge=0)
    max_concurrent_generations: int = Field(default=3, ge=0)
    # A generation slot is a lease: one never released (a worker killed mid-answer) frees itself after this long.
    generation_slot_seconds: int = Field(default=600, ge=1)

    # Document Attachments: how many per message, how big, and how much text may go into the prompt.
    attachments_per_message: int = Field(default=5, ge=1)
    attachment_max_mb: int = Field(default=20, ge=1)
    conversation_attachments_max_mb: int = Field(default=100, ge=1)
    # Roughly four characters to a token. All of a Conversation's Attachments go into the prompt in full, so
    # together they must fit this budget (it should sit well under the model's context window).
    attachment_token_budget: int = Field(default=8000, ge=1)
    # A document that would not fit that budget is not refused: it is chunked and embedded into a partition of the
    # chunk index only its Conversation can search, and each question gets this many of its best passages.
    attachment_passages: int = Field(default=6, ge=1)

    # Image Attachments (PNG, JPG, WEBP) are sent to the Application's chat model as image content parts, so they only
    # make sense with a multimodal model. This one switch turns the whole feature on; when off, the chat does not show
    # the control and the API refuses images with a clear error.
    images_enabled: bool = False
    image_max_mb: int = Field(default=10, ge=1)


class ContextSettings(BaseConfigSettings):
    """Context management: the defaults and hard caps behind every Application's Context budget."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILES,
        env_prefix="CONTEXT__",
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    # The Context window (tokens) of a model configuration that records none, and the most one may record.
    default_window: int = Field(default=8192, ge=1)
    max_window: int = Field(default=262144, ge=1)

    # An Application's Context budget is its window times the usable fraction, less the safety margin (token counts
    # are estimates). Defaults apply to Applications that set none; the max_ values cap what an Admin may set.
    default_usable_fraction: float = Field(default=0.6, gt=0, le=1)
    max_usable_fraction: float = Field(default=0.9, gt=0, le=1)
    safety_margin: float = Field(default=0.1, ge=0, lt=1)
    # How the budget left after the system prompt and question is split (percentages summing to 100). A share one
    # category does not use flows to the others.
    default_passages_share: int = Field(default=50, ge=0, le=100)
    default_history_share: int = Field(default=30, ge=0, le=100)
    default_attachments_share: int = Field(default=20, ge=0, le=100)
    # Passages always kept, however tight the budget; and the most retrieved for one answer, however large it is.
    default_min_passages: int = Field(default=3, ge=0)
    max_passages: int = Field(default=50, ge=1)
    # How a Conversation's earlier turns are kept: "window" (the newest that fit) or "summary" (the window, with the
    # turns that no longer fit replaced by a Conversation summary). And whether follow-ups are rewritten as
    # standalone questions before searching. Defaults for Applications that set neither.
    default_history_mode: Literal["window", "summary"] = "summary"
    default_follow_up_rewrite: bool = True
    # The extra model calls never hold up or fail an answer: a rewrite slower than this falls back to "previous
    # question + this question"; a summary slower than this is abandoned and that Conversation trims instead.
    rewrite_timeout_seconds: float = Field(default=5.0, gt=0)
    summary_timeout_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="after")
    def _shares_make_a_whole(self) -> "ContextSettings":
        if self.default_passages_share + self.default_history_share + self.default_attachments_share != 100:
            raise ValueError("CONTEXT__DEFAULT_PASSAGES_SHARE, _HISTORY_SHARE and _ATTACHMENTS_SHARE must sum to 100")
        return self


class Settings(BaseConfigSettings):
    app_version: str = "0.1.0"
    debug: bool = True
    environment: Literal["development", "staging", "production"] = "development"
    service_name: str = "rag-api"

    postgres_database_url: str = "postgresql://rag_user:rag_password@localhost:5432/rag_db"
    postgres_echo_sql: bool = False
    postgres_pool_size: int = 20
    postgres_max_overflow: int = 0

    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "llama3.2:1b"
    ollama_timeout: int = 300

    pdf_parser: PDFParserSettings = Field(default_factory=PDFParserSettings)
    chunking: ChunkingSettings = Field(default_factory=ChunkingSettings)
    opensearch: OpenSearchSettings = Field(default_factory=OpenSearchSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    vlm: VLMSettings = Field(default_factory=VLMSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    rerank: RerankSettings = Field(default_factory=RerankSettings)
    ingestion: IngestionSettings = Field(default_factory=IngestionSettings)
    connector: ConnectorSettings = Field(default_factory=ConnectorSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    api_keys: ApiKeySettings = Field(default_factory=ApiKeySettings)
    audit: AuditSettings = Field(default_factory=AuditSettings)
    otel: OtelSettings = Field(default_factory=OtelSettings)
    chat: ChatSettings = Field(default_factory=ChatSettings)
    context: ContextSettings = Field(default_factory=ContextSettings)

    @property
    def default_llm_model(self) -> str:
        """The model used when a request names none, for the active ``LLM__PROVIDER``.

        Ollama keeps honouring its legacy ``OLLAMA_MODEL``; any other provider
        uses ``LLM__MODEL``.
        """
        return self.ollama_model if self.llm.provider.lower() == "ollama" else self.llm.model

    @model_validator(mode="after")
    def warn_on_deprecated_vector_dimension(self) -> "Settings":
        legacy = self.opensearch.vector_dimension
        if legacy is not None and legacy != self.embedding.dimension:
            warnings.warn(
                f"OPENSEARCH__VECTOR_DIMENSION={legacy} is deprecated and ignored; the chunk index uses "
                f"EMBEDDING__DIMENSION={self.embedding.dimension}.",
                UserWarning,  # DeprecationWarning is hidden by default, and the operator must see this
                stacklevel=2,
            )
        return self

    @field_validator("postgres_database_url")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not (v.startswith("postgresql://") or v.startswith("postgresql+psycopg2://")):
            raise ValueError("Database URL must start with 'postgresql://' or 'postgresql+psycopg2://'")
        return v


def get_settings() -> Settings:
    return Settings()
