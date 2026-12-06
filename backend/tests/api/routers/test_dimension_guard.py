"""A stale index dimension refuses ingestion while the rest of the API stays up."""

import pytest


@pytest.fixture
def index_dimension():
    return 512


async def test_ingestion_is_refused_with_409(client):
    response = await client.post(
        "/api/v1/knowledge-bases/00000000-0000-0000-0000-000000000001/documents",
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 409
    assert "512" in response.json()["detail"] and "1024" in response.json()["detail"]
    assert "reindex" in response.json()["detail"].lower()


async def test_reprocess_is_refused_with_409(client):
    response = await client.post("/api/v1/documents/00000000-0000-0000-0000-000000000001/reprocess")
    assert response.status_code == 409


async def test_search_and_health_stay_up(client):
    assert (await client.get("/api/v1/health")).status_code == 200
    search = await client.post("/api/v1/hybrid-search/", json={"query": "neural networks"})
    assert search.status_code == 200, search.text


async def test_health_reports_the_index_degraded_without_failing(client):
    response = await client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    component = body["services"]["embeddings_index"]
    assert body["status"] == "degraded" and component["status"] == "mismatch"
    assert "512" in component["indexed"] and "1024" in component["configured"]


async def test_search_falls_back_to_keywords(client):
    search = await client.post("/api/v1/hybrid-search/", json={"query": "neural networks", "use_hybrid": True})
    assert search.status_code == 200, search.text
    assert search.json()["search_mode"] == "bm25"
    from src.main import app

    opensearch = app.state.opensearch_client
    assert opensearch.vector_search_enabled is False
    kwargs = opensearch.search_unified.call_args.kwargs
    assert kwargs["query_embedding"] is None and kwargs["use_hybrid"] is False


class TestAnotherModelOfTheSameDimension:
    @pytest.fixture
    def index_dimension(self):
        return 1024

    @pytest.fixture
    def index_model(self):
        return "an-older-embedding-model"

    async def test_ingestion_is_refused_naming_both_models(self, client):
        response = await client.post(
            "/api/v1/knowledge-bases/00000000-0000-0000-0000-000000000001/documents",
            files={"file": ("a.txt", b"hello", "text/plain")},
        )
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert "an-older-embedding-model" in detail and "ragctl models reindex" in detail

    async def test_health_names_configured_and_indexed_models(self, client):
        body = (await client.get("/api/v1/health")).json()
        component = body["services"]["embeddings_index"]
        assert component["status"] == "mismatch" and component["indexed"].startswith("an-older-embedding-model")
