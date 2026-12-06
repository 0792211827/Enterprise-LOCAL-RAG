from fastapi import APIRouter
from sqlalchemy import text

from ..dependencies import DatabaseDep, EmbeddingIndexStateDep, LLMProviderDep, OpenSearchDep, SettingsDep
from ..schemas.api.health import EmbeddingIndexStatus, HealthResponse, ServiceStatus
from ..services.ollama import OllamaClient

router = APIRouter()


@router.get("/health", response_model=HealthResponse, tags=["Health"])
async def health_check(
    settings: SettingsDep,
    database: DatabaseDep,
    opensearch_client: OpenSearchDep,
    llm: LLMProviderDep,
    embedding_index: EmbeddingIndexStateDep,
) -> HealthResponse:
    """Comprehensive health check endpoint for monitoring and load balancer probes.

    :returns: Service health status with version and connectivity checks
    :rtype: HealthResponse
    """
    services = {}
    overall_status = "ok"

    def _check_service(name: str, check_func, *args, **kwargs):
        """Helper to standardize service health checks."""
        try:
            if kwargs.get("is_async"):
                # Handle async functions separately in the calling code
                return check_func(*args)
            result = check_func(*args)
            services[name] = result
            if result.status != "healthy":
                nonlocal overall_status
                overall_status = "degraded"
        except Exception as e:
            services[name] = ServiceStatus(status="unhealthy", message=str(e))
            overall_status = "degraded"

    # Database check
    def _check_database():
        with database.get_session() as session:
            session.execute(text("SELECT 1"))
        return ServiceStatus(status="healthy", message="Connected successfully")

    # OpenSearch check
    def _check_opensearch():
        if not opensearch_client.health_check():
            return ServiceStatus(status="unhealthy", message="Not responding")
        stats = opensearch_client.get_index_stats()
        return ServiceStatus(
            status="healthy",
            message=f"Index '{stats.get('index_name', 'unknown')}' with {stats.get('document_count', 0)} documents",
        )

    # Run synchronous checks
    _check_service("database", _check_database)
    _check_service("opensearch", _check_opensearch)

    # Read at startup: vectors of another embedding model degrade the service (keyword search only, no ingestion),
    # but the API itself is alive, so this never fails the probe.
    if embedding_index is not None:

        def _describe(model, dimension):
            name = model or "unrecorded model"
            return f"{name} ({dimension})" if dimension else name

        services["embeddings_index"] = EmbeddingIndexStatus(
            status="healthy" if embedding_index.status == "ok" else embedding_index.status,
            message=embedding_index.message,
            configured=_describe(embedding_index.configured_model, embedding_index.configured_dimension),
            indexed=_describe(embedding_index.indexed_model, embedding_index.indexed_dimension)
            if embedding_index.indexed_model or embedding_index.indexed_dimension
            else None,
        )
        if embedding_index.status == "mismatch":
            overall_status = "degraded"

    # Ollama is probed only when the LLM or the embeddings run on it; with other providers it is
    # not part of the deployment at all (docs/adr/0007), so reporting it would only show a false alarm.
    if "ollama" in (settings.llm.provider.lower(), settings.embedding.provider.lower()):
        try:
            ollama_client = OllamaClient(settings)
            ollama_health = await ollama_client.health_check()
            services["ollama"] = ServiceStatus(status=ollama_health["status"], message=ollama_health["message"])
            if ollama_health["status"] != "healthy":
                overall_status = "degraded"
        except Exception as e:
            services["ollama"] = ServiceStatus(status="unhealthy", message=str(e))
            overall_status = "degraded"

    # The configured LLM backend (LLM__PROVIDER), whatever it is.
    try:
        llm_health = await llm.health_check()
        services["llm"] = ServiceStatus(status=llm_health["status"], message=llm_health["message"])
        if llm_health["status"] != "healthy":
            overall_status = "degraded"
    except Exception as e:
        services["llm"] = ServiceStatus(status="unhealthy", message=str(e))
        overall_status = "degraded"

    return HealthResponse(
        status=overall_status,
        version=settings.app_version,
        environment=settings.environment,
        service_name=settings.service_name,
        services=services,
    )
