"""Pydantic request/response schemas for the platform domain API.

These schemas define the public API contract consumed by the Admin Control
Plane frontend. They deliberately avoid leaking ORM internals; every endpoint
returns a typed model rather than an arbitrary dictionary.
"""

from datetime import datetime
from typing import ClassVar, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from src.config import get_settings
from src.models.enums import ProviderKind, ProviderType, RAGStrategy
from src.models.provider import CONTEXT_WINDOW, LLM_API_KEY_REF
from src.services.providers.llm.registry import ENV_REFERENCE_PREFIX


# Embedding defaults are read from the running configuration rather than
# hardcoded. Retrieval always embeds with the process-wide provider
# (`EmbeddingsDep`), so a literal default would persist -- and the admin UI
# would then display -- an embedding model the deployment never actually uses.
def _default_embedding_provider() -> str:
    return get_settings().embedding.provider


def _default_embedding_model() -> str:
    return get_settings().embedding.model


def _default_embedding_dimension() -> int:
    return get_settings().embedding.dimension


class RejectsServerControlled(BaseModel):
    """Input that refuses settings the server controls (retrieval strategy), so a stale client fails loudly."""

    server_controlled: ClassVar[tuple] = ()

    @model_validator(mode="before")
    @classmethod
    def _reject_server_controlled(cls, data):
        if isinstance(data, dict):
            found = sorted(name for name in cls.server_controlled if name in data)
            if found:
                raise ValueError(f"{', '.join(found)} cannot be set: the server controls it")
        return data


# --------------------------------------------------------------------------- #
# Knowledge bases
# --------------------------------------------------------------------------- #
class KnowledgeBaseCreate(RejectsServerControlled):
    server_controlled = ("retrieval_mode", "default_top_k")

    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)
    embedding_provider: str = Field(default_factory=_default_embedding_provider)
    embedding_model: str = Field(default_factory=_default_embedding_model)
    embedding_dimension: int = Field(default_factory=_default_embedding_dimension, ge=1, le=8192)


class KnowledgeBaseUpdate(RejectsServerControlled):
    server_controlled = ("retrieval_mode", "default_top_k")

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)


class KnowledgeBaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    description: Optional[str]
    index_name: str
    embedding_provider: str
    embedding_model: str
    embedding_dimension: int
    document_count: int
    chunk_count: int
    created_at: Optional[datetime]
    updated_at: Optional[datetime]


class KnowledgeBaseGrantEntry(BaseModel):
    """One principal that may retrieve from a knowledge base.

    ``principal_value`` is an IdP claim value: a group name, a raw role value,
    or a subject. ``everyone`` means any authenticated querier and ignores the
    value.
    """

    principal_type: Literal["group", "role", "subject", "everyone"]
    principal_value: str = Field("", max_length=512)

    @model_validator(mode="after")
    def _normalise(self) -> "KnowledgeBaseGrantEntry":
        self.principal_value = self.principal_value.strip()
        if self.principal_type == "everyone":
            self.principal_value = "*"
        elif not self.principal_value:
            raise ValueError(f"principal_value is required for a {self.principal_type} grant")
        return self


class KnowledgeBaseGrantsUpdate(BaseModel):
    """The complete set of grants; replaces whatever was there."""

    grants: List[KnowledgeBaseGrantEntry] = Field(default_factory=list, max_length=500)


class KnowledgeBaseGrantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    principal_type: str
    principal_value: str
    permission: str
    created_at: Optional[datetime]
    created_by: Optional[str]


class KnowledgeBaseRef(BaseModel):
    id: UUID
    name: str
    slug: str


class KnowledgeBaseAccessCheck(BaseModel):
    """What a hypothetical caller could retrieve under the current settings."""

    unrestricted: bool = Field(description="True when no permission filter applies at all")
    reason: str
    knowledge_bases: List[KnowledgeBaseRef]


# --------------------------------------------------------------------------- #
# Documents & ingestion
# --------------------------------------------------------------------------- #
class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    knowledge_base_id: UUID
    title: str
    source_uri: Optional[str]
    content_type: Optional[str]
    file_size_bytes: Optional[int]
    status: str
    error: Optional[str]
    chunk_count: int
    parser_used: Optional[str]
    processed_at: Optional[datetime]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    # A replacement being ingested (state queued/processing) or that failed (state failed, with its error); the
    # Document itself keeps answering from its current content either way.
    replacement: Optional[Dict[str, Optional[str]]] = None
    warnings: List[str] = Field(default_factory=list)
    source_kind: str = "file"  # file | url
    source_url: Optional[str] = None  # a URL Document's page; its Citations link to it


class UrlDocumentCreate(BaseModel):
    """A web page to add to a Knowledge Base. Only hosts on the operator's allowlist are fetched."""

    url: str = Field(..., min_length=1, max_length=2048)
    title: Optional[str] = Field(None, max_length=300)


class DocumentRefreshResponse(BaseModel):
    """The outcome of refreshing a URL Document: ``changed`` is False when the page's content is what it already holds."""

    changed: bool
    document: DocumentResponse


class DocumentRestrictionEntry(KnowledgeBaseGrantEntry):
    """One Principal a Document is restricted to: the same group, role, subject and everyone vocabulary as a grant."""


class DocumentRestrictionsUpdate(BaseModel):
    """The complete set of restrictions; replaces whatever was there. An empty list clears them."""

    restrictions: List[DocumentRestrictionEntry] = Field(default_factory=list, max_length=100)


class DocumentRestrictionWarning(BaseModel):
    principal_type: str
    principal_value: str
    message: str


class DocumentRestrictionsResponse(BaseModel):
    """A Document's restrictions. Empty means it is unrestricted and inherits its knowledge base's grants."""

    document_id: UUID
    restrictions: List[DocumentRestrictionEntry]
    warnings: List[DocumentRestrictionWarning] = Field(
        default_factory=list, description="Values that match no claim value the platform knows of"
    )
    chunks_updated: Optional[int] = Field(None, description="Indexed chunks rewritten in place by this change")


class DocumentAccessCheck(BaseModel):
    """Whether a hypothetical caller could read one Document: a knowledge base grant AND (no restrictions OR a match)."""

    document_id: UUID
    can_read: bool
    reason: str
    knowledge_base_granted: bool
    restricted: bool
    restriction_matched: Optional[bool] = Field(None, description="None when the Document is unrestricted")


class IngestionJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    status: str
    stage: Optional[str]
    error: Optional[str]
    stats: Optional[dict]
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    created_at: Optional[datetime]


# --------------------------------------------------------------------------- #
# Model providers
# --------------------------------------------------------------------------- #
def _mask_key_reference(value: Optional[str]) -> Optional[str]:
    """Show an ``env:NAME`` reference; never return a literal key."""
    if value and not value.startswith(ENV_REFERENCE_PREFIX):
        return "(set)"
    return value


class ProviderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    kind: ProviderKind
    provider_type: ProviderType
    endpoint: Optional[str] = None
    model: str = Field(..., min_length=1)
    api_key_ref: Optional[str] = None
    dimension: Optional[str] = None
    capabilities: Optional[dict] = None
    enabled: bool = True


class ProviderUpdate(BaseModel):
    name: Optional[str] = None
    endpoint: Optional[str] = None
    model: Optional[str] = None
    api_key_ref: Optional[str] = None
    dimension: Optional[str] = None
    capabilities: Optional[dict] = None
    enabled: Optional[bool] = None


class ProviderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    kind: str
    provider_type: str
    endpoint: Optional[str]
    model: str
    # An `env:NAME` reference is shown as is; a literal key is never returned.
    api_key_ref: Optional[str] = None
    dimension: Optional[str]
    capabilities: Optional[dict]
    enabled: bool
    created_at: Optional[datetime]
    updated_at: Optional[datetime]

    @field_validator("api_key_ref")
    @classmethod
    def _mask_literal_key(cls, value):
        return _mask_key_reference(value)


class ProviderTestResult(BaseModel):
    connected: bool
    model_available: Optional[bool] = None
    generation_ok: Optional[bool] = None
    embedding_ok: Optional[bool] = None
    dimension: Optional[int] = None
    latency_ms: Optional[float] = None
    message: str
    detail: Optional[str] = None


# --------------------------------------------------------------------------- #
# RAG applications
# --------------------------------------------------------------------------- #
class ApplicationContext(BaseModel):
    """An Application's Context settings. Any left out keep their current value (or the operator's default)."""

    model_config = ConfigDict(extra="forbid")

    # The fraction of the model's Context window one request may use.
    usable_fraction: Optional[float] = None
    # How the budget left after the system prompt and question is split, in percent (summing to 100).
    passages_share: Optional[int] = None
    history_share: Optional[int] = None
    attachments_share: Optional[int] = None
    # Passages always kept, however tight the budget.
    min_passages: Optional[int] = None
    # "window": the newest turns that fit; "summary": those, with older turns replaced by a Conversation summary.
    history_mode: Optional[Literal["window", "summary"]] = None
    # Rewrite a follow-up as a standalone question before searching.
    follow_up_rewrite: Optional[bool] = None


class ApplicationContextResponse(BaseModel):
    """The Context settings in force: the Application's own, with the operator's defaults for the rest."""

    usable_fraction: float
    passages_share: int
    history_share: int
    attachments_share: int
    min_passages: int
    history_mode: str
    follow_up_rewrite: bool


class ContextDefaultsResponse(BaseModel):
    """What a new Application starts with, and the operator's limits the Context section is checked against."""

    context: ApplicationContextResponse
    # The window of a model configuration that records none (CONTEXT__DEFAULT_WINDOW).
    default_window: int
    max_window: int
    max_usable_fraction: float
    max_passages: int


class ApplicationCreate(RejectsServerControlled):
    server_controlled = ("retrieval_mode", "top_k", "score_threshold")

    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    rag_strategy: RAGStrategy = RAGStrategy.TRADITIONAL
    knowledge_base_ids: List[UUID] = Field(default_factory=list)

    # Model configuration (inline; a ModelConfiguration row is created).
    llm_provider: str = "ollama"
    # Its own chat Inference endpoint; empty means the platform's global provider.
    llm_endpoint: Optional[str] = None
    # An `env:NAME` reference (resolved from the server's environment at use time)
    # or, for compatibility, the key itself.
    llm_api_key_ref: Optional[str] = None
    llm_model: str = "llama3.2:1b"
    # The model's Context window in tokens; empty means the operator's default (CONTEXT__DEFAULT_WINDOW).
    context_window: Optional[int] = None
    embedding_provider: str = Field(default_factory=_default_embedding_provider)
    embedding_model: str = Field(default_factory=_default_embedding_model)
    vlm_enabled: bool = False
    vlm_provider: Optional[str] = None
    vlm_model: Optional[str] = None

    # Generation parameters.
    temperature: float = Field(0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(1024, ge=1, le=32768)
    streaming_enabled: bool = True
    citations_enabled: bool = True
    context: Optional[ApplicationContext] = None


class ApplicationUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    rag_strategy: Optional[RAGStrategy] = None
    knowledge_base_ids: Optional[List[UUID]] = None
    streaming_enabled: Optional[bool] = None
    citations_enabled: Optional[bool] = None
    # Model configuration. An empty llm_endpoint / llm_api_key_ref clears it.
    llm_provider: Optional[str] = None
    llm_endpoint: Optional[str] = None
    llm_api_key_ref: Optional[str] = None
    llm_model: Optional[str] = None
    # Null clears it back to the operator's default.
    context_window: Optional[int] = None
    context: Optional[ApplicationContext] = None


class ModelConfigurationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    llm_provider: str
    llm_endpoint: Optional[str]
    llm_model: str
    embedding_provider: str
    embedding_model: str
    vlm_enabled: bool
    vlm_provider: Optional[str]
    vlm_model: Optional[str]
    generation_params: Optional[dict]
    # An `env:NAME` reference is shown as is; a literal key is never returned.
    llm_api_key_ref: Optional[str] = None
    # None means the operator's default window applies.
    context_window: Optional[int] = None

    @field_validator("generation_params")
    @classmethod
    def _hide_key_reference(cls, value):
        return {k: v for k, v in value.items() if k not in (LLM_API_KEY_REF, CONTEXT_WINDOW)} if value else value

    @field_validator("llm_api_key_ref")
    @classmethod
    def _mask_literal_key(cls, value):
        return _mask_key_reference(value)


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str
    description: Optional[str]
    system_prompt: Optional[str]
    rag_strategy: str
    streaming_enabled: bool
    citations_enabled: bool
    knowledge_bases: List[KnowledgeBaseResponse] = Field(default_factory=list)
    model_configuration: Optional[ModelConfigurationResponse] = None
    context: Optional[ApplicationContextResponse] = None
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    # Populated only on the create response, where the auto-provisioned key's
    # plaintext is surfaced exactly once. Always null on reads.
    api_key: Optional[str] = None


class ApplicationAskRequest(RejectsServerControlled):
    server_controlled = ("top_k",)

    query: str = Field(..., min_length=1, max_length=4000)


class RetrievedSource(BaseModel):
    document_id: Optional[str] = None
    document_title: Optional[str] = None
    chunk_text: str
    score: float
    section_title: Optional[str] = None
    locator: Optional[dict] = None
    locator_text: Optional[str] = None  # where in the source, in words ("slide 7")
    source_url: Optional[str] = None  # the page of a URL Document, which the Citation links to


class ApplicationAskResponse(BaseModel):
    query: str
    answer: str
    sources: List[RetrievedSource] = Field(default_factory=list)
    chunks_used: int


# --------------------------------------------------------------------------- #
# System / monitoring
# --------------------------------------------------------------------------- #
class ComponentHealth(BaseModel):
    name: str
    status: str  # healthy | unhealthy | disabled | unknown; Telemetry: disabled | exporting | failing
    latency_ms: Optional[float] = None
    version: Optional[str] = None
    detail: Optional[str] = None


class SystemHealthResponse(BaseModel):
    status: str
    components: List[ComponentHealth]


class GPUInfo(BaseModel):
    index: int
    name: str
    memory_total_mb: Optional[float] = None
    memory_used_mb: Optional[float] = None
    utilization_percent: Optional[float] = None
    temperature_c: Optional[float] = None


class GPUResponse(BaseModel):
    available: bool
    cuda_version: Optional[str] = None
    driver_version: Optional[str] = None
    gpus: List[GPUInfo] = Field(default_factory=list)
    message: Optional[str] = None


class SecurityStatus(BaseModel):
    """What the deployment actually enforces, so the UI never overstates it."""

    auth_mode: str = Field(description="disabled | jwt | trusted_header")
    api_keys_enforced: bool
    user_token_header: Optional[str] = Field(
        None, description="Header a host app may use to forward its end user's identity (jwt mode)"
    )
    ungranted_kb_access: Literal["deny", "allow"] = Field("deny", description="Whether a Knowledge Base with no Grants is readable")
    admin_bypass_retrieval: bool = Field(False, description="Whether Admins may retrieve from every Knowledge Base")


class DashboardStats(BaseModel):
    knowledge_bases: int
    documents: int
    applications: int
    providers: int
    chunks: int
    ingestion_jobs: int
    ingestion_jobs_by_status: dict


# --------------------------------------------------------------------------- #
# Application API keys
# --------------------------------------------------------------------------- #


class ApiKeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    application_id: UUID
    name: Optional[str] = None
    key_prefix: str
    key_last4: str
    is_active: bool
    created_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None


class ApiKeyCreateRequest(BaseModel):
    name: Optional[str] = Field(None, max_length=200)


class ApiKeyCreateResponse(ApiKeyResponse):
    """Returned once at creation/rotation; ``key`` is never recoverable later."""

    key: str


# --------------------------------------------------------------------------- #
# Provider model discovery
# --------------------------------------------------------------------------- #


class ProviderModel(BaseModel):
    id: str
    name: str


class ProviderModelsResponse(BaseModel):
    reachable: bool
    models: List[ProviderModel] = Field(default_factory=list)
    detail: Optional[str] = None


# --------------------------------------------------------------------------- #
# OpenAI-compatible chat completions
# --------------------------------------------------------------------------- #


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    """Subset of the OpenAI chat-completions contract that we honour.

    Unknown fields are ignored so standard SDK clients work unmodified.
    """

    model_config = ConfigDict(extra="ignore")

    model: str
    messages: List[ChatMessage] = Field(..., min_length=1)
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class ChatCompletionUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionChoice(BaseModel):
    index: int = 0
    message: ChatMessage
    finish_reason: str = "stop"


class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: List[ChatCompletionChoice]
    usage: ChatCompletionUsage = Field(default_factory=ChatCompletionUsage)
