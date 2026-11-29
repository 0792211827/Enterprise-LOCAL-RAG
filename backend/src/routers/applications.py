"""RAG Application management endpoints + test/ask playground."""

from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from src.dependencies import (
    AuditDep,
    EmbeddingsDep,
    LLMProviderDep,
    OpenSearchDep,
    ProviderRegistryDep,
    RerankerDep,
    ScopeDep,
    SessionDep,
    SettingsDep,
    TelemetryDep,
)
from src.models import AuditAction
from src.models.application import RAGApplication
from src.models.provider import CONTEXT_WINDOW, LLM_API_KEY_REF, ModelConfiguration
from src.models.retrieval import RetrievalConfiguration
from src.repositories import (
    ApiKeyRepository,
    ApplicationRepository,
    ProviderRepository,
    RetrievalConfigurationRepository,
)
from src.repositories.knowledge_base import KnowledgeBaseRepository
from src.routers.knowledge_bases import refresh_counts
from src.schemas.api.domain import (
    ApplicationAskRequest,
    ApplicationAskResponse,
    ApplicationCreate,
    ApplicationResponse,
    ApplicationUpdate,
    ContextDefaultsResponse,
    RetrievedSource,
)
from src.schemas.indexing.elements import locator_label
from src.services.applications import answer_for_application, budget_for_question, scope_application
from src.services.applications.context import (
    CONTEXT_KEY,
    ContextOverflow,
    ContextSettingsError,
    application_context,
    check_application_context,
    check_context_window,
    context_window,
    stored_context,
)
from src.services.audit import AuditContext, audited_query
from src.services.providers.llm.registry import ProviderConfigurationError, check_endpoint_allowed
from src.services.slug import slugify

router = APIRouter(prefix="/api/v1/applications", tags=["applications"])

# Updatable fields that live on the application's ModelConfiguration.
MODEL_CONFIGURATION_FIELDS = ("llm_provider", "llm_endpoint", "llm_api_key_ref", "llm_model", "context_window")


def _require_allowed_endpoint(endpoint: Optional[str], settings) -> None:
    """Reject saving an endpoint on a host the operator has not allowed (400)."""
    if not endpoint:
        return
    try:
        check_endpoint_allowed(endpoint, settings.llm.allowed_endpoint_host_list)
    except ProviderConfigurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _context_to_store(payload, settings, application=None) -> Optional[dict]:
    """The Context settings to save (the Application's own, merged with any sent), or None when none were sent.

    :raises HTTPException: 422 naming the operator's limit, for a window or setting outside it.
    """
    try:
        check_context_window(payload.context_window, settings)
        if payload.context is None:
            return None
        stored = {**stored_context(application), **payload.context.model_dump(exclude_none=True)}
        check_application_context(application_context(stored, settings), settings)
        return stored
    except ContextSettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _with_context(application, stored: Optional[dict]) -> None:
    if stored is not None:
        # A fresh dict: the JSON column only notices reassignment.
        application.extra_metadata = {**(application.extra_metadata or {}), CONTEXT_KEY: stored}


def _for_response(application, session, settings):
    """Refresh the nested knowledge-base counters and resolve the Context settings before serialisation.

    The admin UI's readiness strip keys "Knowledge indexed" off these, so
    serving the raw (never-decremented) columns reports an assistant as ready
    when its knowledge base has been emptied.
    """
    for kb in application.knowledge_bases:
        refresh_counts(kb, session)
    application.context = application_context(stored_context(application), settings)
    return application


@router.get("", response_model=List[ApplicationResponse])
def list_applications(session: SessionDep, settings: SettingsDep, limit: int = 100, offset: int = 0):
    repo = ApplicationRepository(session)
    return [_for_response(a, session, settings) for a in repo.get_all(limit=limit, offset=offset)]


@router.post("", response_model=ApplicationResponse, status_code=status.HTTP_201_CREATED)
def create_application(payload: ApplicationCreate, session: SessionDep, settings: SettingsDep):
    _require_allowed_endpoint(payload.llm_endpoint, settings)
    context = _context_to_store(payload, settings)
    repo = ApplicationRepository(session)
    slug = slugify(payload.name)
    if repo.get_by_slug(slug):
        raise HTTPException(status_code=409, detail=f"Application '{slug}' already exists")

    provider_repo = ProviderRepository(session)
    model_config = provider_repo.create_configuration(
        ModelConfiguration(
            name=f"{slug}-model-config",
            llm_provider=payload.llm_provider,
            llm_endpoint=payload.llm_endpoint,
            llm_model=payload.llm_model,
            embedding_provider=payload.embedding_provider,
            embedding_model=payload.embedding_model,
            vlm_enabled=payload.vlm_enabled,
            vlm_provider=payload.vlm_provider,
            vlm_model=payload.vlm_model,
            generation_params={
                "temperature": payload.temperature,
                "max_tokens": payload.max_tokens,
                **({LLM_API_KEY_REF: payload.llm_api_key_ref} if payload.llm_api_key_ref else {}),
                **({CONTEXT_WINDOW: payload.context_window} if payload.context_window else {}),
            },
        )
    )

    retrieval_repo = RetrievalConfigurationRepository(session)
    retrieval_config = retrieval_repo.create(
        RetrievalConfiguration(
            name=f"{slug}-retrieval-config",
            mode=settings.retrieval.mode,
            top_k=settings.retrieval.top_k,
            score_threshold=settings.retrieval.score_threshold,
        )
    )

    application = RAGApplication(
        name=payload.name,
        slug=slug,
        description=payload.description,
        system_prompt=payload.system_prompt,
        rag_strategy=payload.rag_strategy.value,
        model_configuration_id=model_config.id,
        retrieval_configuration_id=retrieval_config.id,
        streaming_enabled=payload.streaming_enabled,
        citations_enabled=payload.citations_enabled,
    )
    _with_context(application, context)
    application = repo.create(application)
    if payload.knowledge_base_ids:
        repo.set_knowledge_bases(application, payload.knowledge_base_ids)

    # Provision a default key up front so the caller leaves creation with a
    # usable endpoint. The plaintext is attached transiently and returned once.
    _, raw_key = ApiKeyRepository(session).create(application.id, name="Default key")
    application.api_key = raw_key
    return _for_response(application, session, settings)


@router.get("/context-defaults", response_model=ContextDefaultsResponse)
def get_context_defaults(settings: SettingsDep):
    """The Context settings a new Application starts with, and the operator's caps, for the form and its preview."""
    caps = settings.context
    return ContextDefaultsResponse(
        context=application_context({}, settings),
        default_window=caps.default_window,
        max_window=caps.max_window,
        max_usable_fraction=caps.max_usable_fraction,
        max_passages=caps.max_passages,
    )


@router.get("/{application_id}", response_model=ApplicationResponse)
def get_application(application_id: UUID, session: SessionDep, settings: SettingsDep):
    repo = ApplicationRepository(session)
    application = repo.get_by_id(application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    return _for_response(application, session, settings)


@router.patch("/{application_id}", response_model=ApplicationResponse)
def update_application(application_id: UUID, payload: ApplicationUpdate, session: SessionDep, settings: SettingsDep):
    _require_allowed_endpoint(payload.llm_endpoint, settings)
    repo = ApplicationRepository(session)
    application = repo.get_by_id(application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    _with_context(application, _context_to_store(payload, settings, application))

    data = payload.model_dump(exclude_unset=True)
    data.pop("context", None)
    kb_ids = data.pop("knowledge_base_ids", None)
    if "rag_strategy" in data and data["rag_strategy"] is not None:
        data["rag_strategy"] = data["rag_strategy"].value
    model_fields = {key: data.pop(key) for key in MODEL_CONFIGURATION_FIELDS if key in data}
    application = repo.update(application, data)
    if model_fields and application.model_configuration is not None:
        ProviderRepository(session).update_configuration(application.model_configuration, model_fields)
    if kb_ids is not None:
        repo.set_knowledge_bases(application, kb_ids)
    return _for_response(application, session, settings)


@router.delete("/{application_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_application(application_id: UUID, session: SessionDep):
    repo = ApplicationRepository(session)
    application = repo.get_by_id(application_id)
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    repo.delete(application)
    return None


@router.post("/{application_id}/ask", response_model=ApplicationAskResponse)
async def ask_application(
    application_id: UUID,
    payload: ApplicationAskRequest,
    session: SessionDep,
    opensearch: OpenSearchDep,
    embeddings: EmbeddingsDep,
    llm: LLMProviderDep,
    providers: ProviderRegistryDep,
    reranker: RerankerDep,
    scope: ScopeDep,
    audit_recorder: AuditDep,
    telemetry: TelemetryDep,
    settings: SettingsDep,
    request: Request,
):
    """Answer a question using the application's stored configuration.

    The application's stored retrieval configuration and model drive the request end-to-end.
    """
    repo = ApplicationRepository(session)
    application = repo.get_by_id(application_id)
    if not application:
        telemetry.observe_application(None)
        raise HTTPException(status_code=404, detail="Application not found")

    try:
        provider = providers.for_application(application, default=llm)
    except ProviderConfigurationError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    # Assembled to the Context budget like /v1/chat/completions, so the playground shows what an API caller gets.
    try:
        budget = budget_for_question(application, settings, payload.query)
    except ContextOverflow as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    with audited_query(
        audit_recorder,
        AuditContext.capture(request),
        action=AuditAction.QUERY_ANSWER.value,
        query=payload.query,
        decision=scope_application(application, scope),
        application_id=application.id,
    ) as audit:
        result = await answer_for_application(
            application=application,
            query=payload.query,
            opensearch=opensearch,
            embeddings=embeddings,
            llm=provider,
            scope=scope,
            reranker=reranker,
            context_window=context_window(application, settings),
            budget=budget,
        )
        audit.answer, audit.hits, audit.model, audit.details = result.answer, result.hits, result.model, result.details
        audit.note_rerank(result.rerank)

    sources = [
        RetrievedSource(
            document_id=str(h.get("document_id")) if h.get("document_id") else None,
            document_title=h.get("title"),
            chunk_text=h.get("chunk_text", ""),
            score=float(h.get("score", 0.0)),
            section_title=h.get("section_title"),
            locator=h.get("locator"),
            locator_text=locator_label(h.get("locator")),
            source_url=h.get("source_url"),
        )
        for h in result.hits
    ]

    return ApplicationAskResponse(
        query=payload.query,
        answer=result.answer,
        sources=sources if application.citations_enabled else [],
        chunks_used=len(result.chunks),
    )
