import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from src.services.providers.llm.registry import ProviderRegistry


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Async backend for testing."""
    return "asyncio"


@pytest.fixture
def index_dimension():
    """The vector dimension the fake chunk index already holds (matches the default config)."""
    return 1024


@pytest.fixture
def index_model():
    """The embedding model the fake chunk index records; None: the configured one (the index agrees)."""
    return None


def _make_opensearch_mock(index_dimension: int = 1024, index_model: str | None = None) -> MagicMock:
    from src.config import get_settings
    from src.services.opensearch.client import IndexEmbeddingIdentity

    client = MagicMock()
    client.index_name = "rag-documents-chunks"
    client.vector_search_enabled = True
    client.get_embedding_dimension = MagicMock(return_value=index_dimension)
    client.get_index_embedding_identity = MagicMock(
        return_value=IndexEmbeddingIdentity(index_dimension, index_model or get_settings().embedding.model)
    )
    client.health_check = MagicMock(return_value=True)
    client.get_index_stats = MagicMock(
        return_value={"index_name": "rag-documents-chunks", "document_count": 0}
    )
    client.setup_indices = MagicMock(return_value={"hybrid_index": True})
    client.client = MagicMock()
    client.client.count = MagicMock(return_value={"count": 0})
    default_hits = {
        "total": 1,
        "hits": [
            {
                "chunk_text": "Neural networks are function approximators.",
                "title": "Deep Learning",
                "document_id": "doc-1",
                "score": 0.9,
                "section_title": "Intro",
            }
        ],
    }
    client.search_unified = MagicMock(return_value=default_hits)
    client.search_chunks_hybrid = MagicMock(return_value=default_hits)
    client.search_chunks_vector = MagicMock(return_value=default_hits)
    return client


def _make_llm_mock() -> AsyncMock:
    client = AsyncMock()
    client.default_model = "llama3.2:1b"
    client.health_check = AsyncMock(return_value={"status": "healthy", "message": "ok"})
    client.list_models = AsyncMock(return_value=[{"name": "llama3.2:1b"}])
    client.generate_rag_answer = AsyncMock(
        return_value={"answer": "Mock answer", "sources": [], "confidence": "medium", "citations": []}
    )
    return client


def _make_llm_for_endpoint(provider_type, endpoint, api_key, model) -> AsyncMock:
    """Per-application providers are fakes too: no test ever opens a socket to an endpoint."""
    client = _make_llm_mock()
    client.endpoint = endpoint
    return client


# Test modules that pin an Audit log event's exact ``details``. With telemetry on an event's details also hold the
# trace ID (by design), so these run with telemetry off; tests/api/test_telemetry_correlation.py covers it on.
PINS_AUDIT_DETAILS = frozenset({"test_audit_legacy_paths", "test_rerank_paths"})


@pytest.fixture
def telemetry(request):
    """The telemetry every API test runs with: real, in memory, rejecting any label outside the allow-list.

    ``RAG_TEST_TELEMETRY=off`` runs the whole suite with telemetry off instead, to show that instrumentation
    changes no behaviour; tests that read what was emitted skip themselves then.
    """
    from src.services.telemetry import NOOP_TELEMETRY, make_in_memory_telemetry

    off = os.environ.get("RAG_TEST_TELEMETRY", "on") == "off" or request.module.__name__.rsplit(".", 1)[-1] in PINS_AUDIT_DETAILS
    return NOOP_TELEMETRY if off else make_in_memory_telemetry()


@pytest.fixture
async def client(monkeypatch, index_dimension, index_model, telemetry):
    """HTTP client for API testing with the whole platform mocked (offline)."""
    import src.main as main

    mock_database = MagicMock()
    mock_session = MagicMock()
    mock_database.get_session.return_value.__enter__.return_value = mock_session
    mock_database.get_session.return_value.__exit__.return_value = None

    embeddings = AsyncMock()
    embeddings.embed_query = AsyncMock(return_value=[0.1] * 1024)
    embeddings.embed_passages = AsyncMock(return_value=[[0.1] * 1024])

    monkeypatch.setattr(main, "make_database", lambda: mock_database)
    monkeypatch.setattr(main, "make_telemetry", lambda settings: telemetry)
    monkeypatch.setattr(main, "make_opensearch_client", lambda: _make_opensearch_mock(index_dimension, index_model))
    monkeypatch.setattr(main, "make_pdf_parser_service", lambda: MagicMock())
    monkeypatch.setattr(main, "make_embeddings_service", lambda: embeddings)
    # One mock backs both: with LLM__PROVIDER=ollama (the default) the provider
    # *is* an OllamaClient, so tests that drive app.state.ollama_client also
    # drive the provider the answer paths now use.
    llm_mock = _make_llm_mock()
    monkeypatch.setattr(main, "make_ollama_client", lambda: llm_mock)
    monkeypatch.setattr(main, "make_llm_provider", lambda settings: llm_mock)
    monkeypatch.setattr(main, "make_provider_registry", lambda settings: ProviderRegistry(builder=_make_llm_for_endpoint))
    monkeypatch.setattr(main, "make_reranker", lambda settings: None)
    monkeypatch.setattr(main, "make_vlm_provider", lambda settings: None)
    monkeypatch.setattr(main, "make_url_fetcher", lambda settings: None)
    monkeypatch.setattr(main, "make_cache_client", lambda settings: None)
    # The restart sweep over interrupted ingestion has nothing to find in a mock database.
    monkeypatch.setattr(main, "resume_interrupted", AsyncMock(return_value=0))
    monkeypatch.setattr(main, "make_chat_limiter", lambda settings: None)
    # Pin auditing off for the same reason as auth below: tests that exercise
    # the audit trail install their own recorder.
    from src.services.audit import NoopAuditRecorder

    monkeypatch.setattr(main, "make_audit_recorder", lambda settings, database: NoopAuditRecorder())
    # Pin auth off so a developer's .env (e.g. AUTH__MODE=jwt) cannot change
    # the behaviour these tests assert.
    from src.auth import DisabledAuthenticator

    monkeypatch.setattr(main, "make_authenticator", lambda settings: DisabledAuthenticator())

    async with LifespanManager(main.app) as manager:
        async with AsyncClient(
            transport=ASGITransport(app=manager.app), base_url="http://test"
        ) as http_client:
            yield http_client
