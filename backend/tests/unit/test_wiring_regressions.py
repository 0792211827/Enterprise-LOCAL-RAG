"""Regression tests for wiring defects that unit mocks previously hid.

Each test here pins a real call contract between two collaborators. The bugs
these cover all passed the existing suite because the collaborator was replaced
by a ``MagicMock``, which happily accepts any signature or attribute.
"""

import sys
import threading
import time
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from src.config import Settings
from src.dependencies import get_agentic_rag_service
from src.schemas.indexing.elements import Locator
from src.services.agents.factory import make_agentic_rag_service
from src.services.indexing.text_chunker import TextChunker
from src.services.ollama.client import OllamaClient
from src.services.providers.embeddings.huggingface_provider import HuggingFaceEmbeddingProvider


class TestAgenticServiceWiring:
    """`/api/v1/ask-agentic` builds its service through the DI provider."""

    def test_factory_accepts_model_and_applies_it(self):
        service = make_agentic_rag_service(
            opensearch_client=MagicMock(),
            ollama_client=MagicMock(),
            embeddings_client=MagicMock(),
            model="llama3.2:1b",
        )
        assert service.graph_config.model == "llama3.2:1b"

    def test_factory_without_model_keeps_default(self):
        service = make_agentic_rag_service(
            opensearch_client=MagicMock(),
            ollama_client=MagicMock(),
            embeddings_client=MagicMock(),
        )
        assert service.graph_config.model

    def test_dependency_provider_constructs_service(self):
        """The provider passes ``model=``; the factory must accept it."""
        settings = Settings()
        service = get_agentic_rag_service(MagicMock(), MagicMock(), MagicMock(), settings)
        assert service.graph_config.model == settings.ollama_model


class TestOllamaLangChainModel:
    """Every agent node calls ``ollama_client.get_langchain_model(...)``."""

    def test_client_exposes_get_langchain_model(self):
        assert hasattr(OllamaClient, "get_langchain_model")

    def test_returns_model_bound_to_client_config(self):
        client = OllamaClient(Settings())
        model = client.get_langchain_model(model="llama3.2:1b", temperature=0.0)

        assert model.model == "llama3.2:1b"
        assert model.base_url == client.base_url
        # Nodes rely on both of these.
        assert hasattr(model, "ainvoke")
        assert hasattr(model, "with_structured_output")

    def test_falls_back_to_default_model(self):
        client = OllamaClient(Settings())
        assert client.get_langchain_model().model == client.default_model


class TestShortDocumentChunking:
    """Documents below ``min_chunk_size`` words still produce one chunk."""

    @pytest.fixture
    def chunker(self):
        return TextChunker(chunk_size=600, overlap_size=100, min_chunk_size=100)

    def test_below_minimum_returns_single_chunk(self, chunker):
        text = "RAG grounds model answers in retrieved documents."
        chunks = chunker.chunk_text(text, "doc-1")

        assert len(chunks) == 1
        assert chunks[0].text == text
        assert chunks[0].metadata.word_count == len(text.split())

    def test_chunk_document_handles_short_full_text(self, chunker):
        chunks = chunker.chunk_document(title="T", abstract="A", full_text="only a few words", document_id="d")
        assert len(chunks) == 1

    def test_empty_text_returns_no_chunks(self, chunker):
        assert chunker.chunk_text("   ", "doc-1") == []


class TestEmbeddingModelLoadIsSerialised:
    """``embed_*`` dispatches through ``asyncio.to_thread``, so loads can race.

    Each racing thread would otherwise build its own SentenceTransformer; at
    ~2.3GB for bge-m3 a handful of concurrent ingestions exhausts container
    memory.
    """

    def test_concurrent_threads_build_model_once(self, monkeypatch):
        provider = HuggingFaceEmbeddingProvider(model_name="fake-model", dimension=1024)
        constructions = []

        def slow_ctor(name, device=None):
            constructions.append(name)
            time.sleep(0.05)  # widen the race window
            model = MagicMock()
            model.get_sentence_embedding_dimension.return_value = 1024
            return model

        fake_module = types.ModuleType("sentence_transformers")
        fake_module.SentenceTransformer = slow_ctor
        monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)

        threads = [threading.Thread(target=provider._ensure_model) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(constructions) == 1
        assert provider._model is not None


class TestIndexPayloadMatchesMapping:
    """The chunk index mapping is ``dynamic: strict``.

    Any field ``IngestionService`` writes that the mapping does not declare makes
    OpenSearch reject the whole bulk request with
    ``strict_dynamic_mapping_exception``, failing every ingestion. Unit tests
    mock ``bulk_index_chunks``, so only this contract check catches it.
    """

    def test_every_written_field_is_mapped(self):
        from types import SimpleNamespace

        from src.services.ingestion.service import IngestionService
        from src.services.opensearch.index_config_hybrid import DOCUMENT_CHUNKS_MAPPING

        mapping = DOCUMENT_CHUNKS_MAPPING["mappings"]
        assert mapping["dynamic"] == "strict", "test only meaningful for a strict mapping"
        mapped = set(mapping["properties"])

        service = IngestionService(chunker=MagicMock(), embeddings_provider=MagicMock(), opensearch_client=MagicMock())
        document = SimpleNamespace(
            id="doc-1",
            knowledge_base_id="kb-1",
            title="Doc",
            extra_metadata={"source": {"kind": "url", "url": "https://docs.example.com/"}},
            source_url="https://docs.example.com/",
        )
        knowledge_base = SimpleNamespace(embedding_model="BAAI/bge-m3")
        chunk = SimpleNamespace(
            text="chunk text",
            metadata=SimpleNamespace(chunk_index=0, word_count=2, start_char=0, end_char=10, section_title=None),
            locator=Locator(kind="table", sheet="Codes", row_start=2, row_end=9, heading_path=["A"], page=1, slide=3),
        )

        payload = service._build_index_payload(
            document, knowledge_base, [chunk], [[0.0] * 1024], restriction_keys=["group:hr-leads"]
        )
        written = set(payload[0]["chunk_data"]) | {"embedding"}

        assert not (written - mapped), f"unmapped fields would be rejected: {sorted(written - mapped)}"
        locator_fields = set(payload[0]["chunk_data"]["locator"])
        assert not (locator_fields - set(mapping["properties"]["locator"]["properties"])), "an unmapped locator field is rejected"

    def test_the_ingestion_service_calls_what_the_parser_and_chunker_offer(self):
        import inspect

        from src.services.pdf_parser.parser import PDFParserService

        assert list(inspect.signature(PDFParserService.parse_document).parameters)[1:] == ["path"]
        assert list(inspect.signature(PDFParserService.extract_images).parameters)[1:] == ["path", "load"]

    def test_the_ingestion_service_is_built_with_the_collaborators_the_callers_pass(self):
        import inspect

        from src.services.ingestion.factory import make_ingestion_service
        from src.services.ingestion.url_fetch import UrlFetcher
        from src.services.providers.vlm.base import VLMProvider

        assert list(inspect.signature(make_ingestion_service).parameters) == [
            "opensearch", "embeddings", "pdf_parser", "settings", "vlm_provider", "url_fetcher", "telemetry",
        ]
        assert list(inspect.signature(VLMProvider.describe_image).parameters)[1:] == ["image_base64", "prompt", "model"]
        assert list(inspect.signature(UrlFetcher.check).parameters)[1:] == ["url"]
        assert list(inspect.signature(UrlFetcher.fetch).parameters)[1:] == ["url"]
        assert list(inspect.signature(TextChunker.chunk_elements).parameters)[1:] == ["elements", "document_id"]


class TestProviderRegistryWiring:
    """The registry's real builder (the API tests inject fakes) must construct real providers."""

    @pytest.fixture
    def registry(self):
        from src.services.providers.llm.factory import make_provider_registry

        return make_provider_registry(Settings())

    def test_openai_compatible_endpoint_gets_its_key(self, registry):
        from src.services.providers.llm.openai_compatible_provider import OpenAICompatibleLLMProvider

        provider = registry.for_endpoint("openai-compatible", "http://gpu:8000/v1/", "sk-1", "qwen")
        assert isinstance(provider, OpenAICompatibleLLMProvider)
        assert provider.endpoint == "http://gpu:8000/v1"
        assert provider._headers["Authorization"] == "Bearer sk-1"

    def test_ollama_endpoint_is_the_clients_host(self, registry):
        provider = registry.for_endpoint("ollama", "http://gpu:11434", None, "llama3.2:1b")
        assert isinstance(provider, OllamaClient)
        assert provider.base_url == "http://gpu:11434"

    def test_providers_are_cached_per_type_address_and_key(self, registry):
        first = registry.for_endpoint("openai-compatible", "http://gpu:8000/v1", "k1")
        assert registry.for_endpoint("OpenAI-Compatible", "http://gpu:8000/v1/", "k1") is first
        assert registry.for_endpoint("openai-compatible", "http://gpu:8000/v1", "k2") is not first
        assert registry.for_endpoint("ollama", "http://gpu:8000/v1", "k1") is not first

    def test_an_unknown_provider_type_is_refused_clearly(self, registry):
        from src.services.providers.llm.registry import ProviderConfigurationError

        with pytest.raises(ProviderConfigurationError, match="huggingface"):
            registry.for_endpoint("huggingface", "http://gpu", None)

    def test_an_application_without_an_endpoint_uses_the_default(self, registry):
        default = object()
        application = SimpleNamespace(model_configuration=SimpleNamespace(llm_endpoint=None))
        assert registry.for_application(application, default=default) is default
        assert registry.for_application(SimpleNamespace(model_configuration=None), default=default) is default


class TestContextWindowWiring:
    """The answer path passes ``context_window`` to whichever provider an Application uses."""

    @pytest.mark.parametrize("method", ["generate_rag_answer", "generate_rag_answer_stream"])
    def test_every_provider_accepts_the_context_window(self, method):
        import inspect

        from src.services.providers.llm.base import LLMProvider
        from src.services.providers.llm.openai_compatible_provider import OpenAICompatibleLLMProvider

        for provider in (LLMProvider, OllamaClient, OpenAICompatibleLLMProvider):
            assert "context_window" in inspect.signature(getattr(provider, method)).parameters, (provider, method)


class TestSingleRetrievalSeam:
    """Every retrieval path searches through ``services.retrieval.retrieve``.

    That function owns scope intersection and filtering, so rerank and Document
    restrictions can be added once. A caller that searched directly would skip them.
    """

    SEARCH_METHODS = ("search_unified", "search_chunks_vector", "search_chunks_hybrid", "search_papers")
    ALLOWED = {"services/retrieval.py", "services/opensearch/client.py"}

    def test_no_caller_searches_the_index_directly(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[2] / "src"
        offenders = []
        for path in root.rglob("*.py"):
            relative = path.relative_to(root).as_posix()
            if relative in self.ALLOWED:
                continue
            text = path.read_text()
            offenders += [f"{relative}: .{m}(" for m in self.SEARCH_METHODS if f".{m}(" in text]
        assert offenders == [], f"search through services.retrieval.retrieve instead: {offenders}"

    def test_retrieve_signature_is_pinned(self):
        import inspect

        from src.services.retrieval import retrieve

        params = inspect.signature(retrieve).parameters
        assert list(params)[:3] == ["opensearch", "embeddings", "query"]
        assert all(params[name].kind is inspect.Parameter.KEYWORD_ONLY for name in list(params)[3:])
        assert {
            "scope", "requested_kb_ids", "mode", "size", "from_", "categories", "latest", "min_score",
            "query_embedding", "fall_back_to_bm25",
        } <= set(params)


    def test_the_index_client_accepts_what_the_seam_passes_for_document_restrictions(self):
        import inspect

        from src.services.opensearch.client import OpenSearchClient

        for method in ("search_unified", "search_chunks_vector", "search_chunks_hybrid"):
            assert "principal_keys" in inspect.signature(getattr(OpenSearchClient, method)).parameters, method
        assert list(inspect.signature(OpenSearchClient.set_document_restrictions).parameters)[1:] == ["document_id", "principal_keys"]


class TestConnectorCollaborators:
    """The Connector job calls the ingestion service and index client by keyword; a mock would accept any of them."""

    def test_the_calls_the_sync_makes_exist_with_those_signatures(self):
        import inspect

        from src.services.ingestion.service import IngestionService
        from src.services.opensearch.client import OpenSearchClient

        assert list(inspect.signature(IngestionService.ingest_document).parameters)[1:] == [
            "document", "job", "document_repo", "ingestion_repo", "knowledge_base"
        ]
        assert list(inspect.signature(OpenSearchClient.purge_document_chunks).parameters)[1:] == ["document_id"]
        assert hasattr(OpenSearchClient, "setup_indices")


class TestChatCollaborators:
    """Chat leans on collaborators whose real signatures a mock would hide."""

    def test_both_real_providers_accept_conversation_history(self):
        import inspect

        from src.services.providers.llm.openai_compatible_provider import OpenAICompatibleLLMProvider

        for cls in (OpenAICompatibleLLMProvider, OllamaClient):
            assert "history" in inspect.signature(cls.generate_rag_answer_stream).parameters, cls

    def test_the_ollama_prompt_carries_the_conversation_so_far(self):
        from src.services.ollama.prompts import RAGPromptBuilder

        history = [{"role": "user", "content": "Refund window?"}, {"role": "assistant", "content": "14 days."}]
        prompt = RAGPromptBuilder().create_rag_prompt("and EU?", [], history=history)
        assert prompt.index("User: Refund window?") < prompt.index("Assistant: 14 days.") < prompt.index("and EU?")
        assert "Conversation so far" not in RAGPromptBuilder().create_rag_prompt("q", [])


class TestModelSideCalls:
    """The follow-up rewrite and the Conversation summary call ``generate`` on the real providers, not just a mock."""

    async def test_the_openai_compatible_provider_returns_the_text_at_temperature_zero(self):
        import json

        import httpx
        from src.services.chat.follow_up import ask_model
        from src.services.providers.llm.openai_compatible_provider import OpenAICompatibleLLMProvider

        sent = []

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": " Standalone? "}}]})

        provider = OpenAICompatibleLLMProvider("http://model/v1", "served", transport=httpx.MockTransport(handler))

        assert await ask_model(provider, "served", "Rewrite this", 8192) == "Standalone?"
        assert sent[0]["temperature"] == 0.0 and sent[0]["messages"] == [{"role": "user", "content": "Rewrite this"}]

    async def test_ollama_is_given_temperature_and_window_as_options(self, monkeypatch):
        import json

        import httpx
        from src.services.chat.follow_up import ask_model

        sent = []

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"response": "Standalone?", "prompt_eval_count": 1, "eval_count": 1})

        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

        assert await ask_model(OllamaClient(Settings()), "llama3.2:1b", "Rewrite this", 8192) == "Standalone?"
        assert sent[0]["options"] == {"temperature": 0.0, "num_ctx": 8192} and sent[0]["stream"] is False


class TestTelemetryCollaborators:
    """Telemetry is built from settings like every other collaborator, and really speaks OTLP/HTTP to a collector."""

    @pytest.fixture
    def collector(self):
        import http.server
        import threading

        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}", received
        server.shutdown()

    def enable(self, monkeypatch, endpoint):
        monkeypatch.setenv("OTEL__ENABLED", "true")
        monkeypatch.setenv("OTEL__ENDPOINT", endpoint)
        monkeypatch.setenv("OTEL__EXPORT_TIMEOUT", "1")

    def test_the_factory_is_a_noop_unless_enabled(self):
        from src.services.telemetry import make_telemetry

        telemetry = make_telemetry(Settings())

        assert telemetry.enabled is False and telemetry.export_state == "disabled"

    def test_an_enabled_factory_sends_metrics_and_traces_to_the_collectors_otlp_paths(self, monkeypatch, collector):
        from src.services.telemetry import make_telemetry

        endpoint, received = collector
        self.enable(monkeypatch, endpoint)
        telemetry = make_telemetry(Settings())

        request = telemetry.start_request("GET", "abc")
        request.finish("/api/v1/health", 200)
        telemetry.shutdown()

        assert telemetry.enabled and telemetry.export_state == "exporting"
        assert {"/v1/traces", "/v1/metrics"} <= set(received)

    def test_a_queue_smaller_than_one_export_batch_is_still_a_valid_setting(self, monkeypatch, collector):
        from src.services.telemetry import make_telemetry

        endpoint, _ = collector
        self.enable(monkeypatch, endpoint)
        monkeypatch.setenv("OTEL__QUEUE_SIZE", "100")

        telemetry = make_telemetry(Settings())
        telemetry.shutdown()

        assert telemetry.enabled

    def test_an_unreachable_collector_costs_a_warning_and_never_an_error(self, monkeypatch, caplog):
        from src.services.telemetry import make_telemetry

        self.enable(monkeypatch, "http://127.0.0.1:1")  # nothing listens here
        telemetry = make_telemetry(Settings())

        with caplog.at_level("WARNING"):
            request = telemetry.start_request("GET", "abc")
            request.finish("/api/v1/health", 200)
            telemetry.shutdown()

        assert telemetry.export_state == "failing"
        assert len([r for r in caplog.records if "is being dropped" in r.getMessage()]) == 1  # once for the outage, not once per signal

    def test_the_dependency_reads_the_apps_telemetry_and_defaults_to_none_emitted(self):
        from src.dependencies import get_telemetry
        from src.services.telemetry import NOOP_TELEMETRY

        built = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(telemetry="the one the lifespan built")))
        bare = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

        assert get_telemetry(built) == "the one the lifespan built"
        assert get_telemetry(bare) is NOOP_TELEMETRY


class TestEmbeddingIndexGuardCollaborators:
    """The startup guard drives the index client through methods a MagicMock would accept under any name."""

    def test_the_guard_calls_exist_on_the_real_client(self):
        import inspect

        from src.services.opensearch.client import OpenSearchClient

        assert list(inspect.signature(OpenSearchClient.get_index_embedding_identity).parameters) == ["self"]
        assert list(inspect.signature(OpenSearchClient.chunk_embedding_models).parameters)[:1] == ["self"]
        assert list(inspect.signature(OpenSearchClient.record_embedding_identity).parameters)[1:] == [
            "model", "dimension", "provider"
        ]
        assert OpenSearchClient.vector_search_enabled is True

    def test_the_reindex_command_passes_the_configured_model(self):
        import inspect

        from src.services.opensearch.reindex import run_reindex

        assert {"embedding_model", "embedding_provider"} <= set(inspect.signature(run_reindex).parameters)
