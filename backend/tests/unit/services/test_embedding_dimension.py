"""The embedding settings drive the chunk index mapping, and an index built from other ones is detected."""

import warnings
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from opensearchpy.exceptions import RequestError
from src.config import Settings
from src.services.opensearch.client import IndexEmbeddingIdentity, OpenSearchClient
from src.services.opensearch.dimension_guard import check_index_embeddings


def _created_dimension(settings: Settings) -> int:
    client = OpenSearchClient(host="http://localhost:9200", settings=settings)
    client.client = MagicMock()
    client.client.indices.exists.return_value = False
    client._create_hybrid_index()
    body = client.client.indices.create.call_args.kwargs["body"]
    return body["mappings"]["properties"]["embedding"]["dimension"]


def test_default_mapping_dimension_is_unchanged():
    assert _created_dimension(Settings()) == 1024


def test_new_index_follows_embedding_dimension(monkeypatch):
    monkeypatch.setenv("EMBEDDING__DIMENSION", "768")
    assert _created_dimension(Settings()) == 768


def test_deprecated_vector_dimension_does_not_drive_the_mapping(monkeypatch):
    monkeypatch.setenv("EMBEDDING__DIMENSION", "768")
    monkeypatch.setenv("OPENSEARCH__VECTOR_DIMENSION", "512")
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        assert _created_dimension(Settings()) == 768


def test_deprecated_vector_dimension_warns_when_it_disagrees(monkeypatch):
    monkeypatch.setenv("OPENSEARCH__VECTOR_DIMENSION", "512")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Settings()
    assert any("OPENSEARCH__VECTOR_DIMENSION" in str(w.message) for w in caught)


def test_deprecated_vector_dimension_is_quiet_when_it_agrees(monkeypatch):
    monkeypatch.setenv("OPENSEARCH__VECTOR_DIMENSION", "1024")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Settings()
    assert not any("OPENSEARCH__VECTOR_DIMENSION" in str(w.message) for w in caught)


def test_a_new_index_records_the_configured_embedding_model(monkeypatch):
    monkeypatch.setenv("EMBEDDING__MODEL", "nomic-embed-text")
    client = OpenSearchClient(host="http://localhost:9200", settings=Settings())
    client.client = MagicMock()
    client.client.indices.exists.return_value = False
    client._create_hybrid_index()
    meta = client.client.indices.create.call_args.kwargs["body"]["mappings"]["_meta"]
    assert meta["embedding"]["model"] == "nomic-embed-text" and meta["embedding"]["dimension"] == 1024


def test_an_index_created_concurrently_by_another_process_counts_as_existing():
    # The API and the connector both run setup_indices on a fresh volume; the loser of the race must not crash.
    client = OpenSearchClient(host="http://localhost:9200", settings=Settings())
    client.client = MagicMock()
    client.client.indices.exists.return_value = False
    client.client.indices.create.side_effect = RequestError(
        400, "resource_already_exists_exception", {"error": {"type": "resource_already_exists_exception"}}
    )
    assert client._create_hybrid_index() is False


def test_other_index_creation_errors_still_raise():
    client = OpenSearchClient(host="http://localhost:9200", settings=Settings())
    client.client = MagicMock()
    client.client.indices.exists.return_value = False
    client.client.indices.create.side_effect = RequestError(400, "mapper_parsing_exception", {})
    with pytest.raises(RequestError):
        client._create_hybrid_index()


def _opensearch(index_dimension, model="BAAI/bge-m3", labels=None):
    client = MagicMock()
    client.index_name = "rag-documents-chunks"
    client.get_index_embedding_identity.return_value = (
        None if index_dimension is None else IndexEmbeddingIdentity(index_dimension, model)
    )
    client.chunk_embedding_models.return_value = labels or {}
    return client


def _check(client, dimension=1024, model="BAAI/bge-m3"):
    return check_index_embeddings(client, SimpleNamespace(model=model, dimension=dimension, provider="huggingface"))


def test_matching_index_sets_no_guard():
    state = _check(_opensearch(1024))
    assert state.status == "ok" and state.ingestion_refusal is None and state.vector_search_enabled


def test_model_names_are_compared_normalized():
    assert _check(_opensearch(1024, model="bge-m3:latest"), model=" BGE-M3 ").status == "ok"


def test_missing_index_sets_no_guard():
    assert _check(_opensearch(None)).ingestion_refusal is None


def test_dimension_mismatch_explains_the_fix_and_disables_vector_search():
    state = _check(_opensearch(1024), dimension=768)
    assert state.status == "mismatch" and not state.vector_search_enabled
    assert "1024" in state.ingestion_refusal and "768" in state.ingestion_refusal
    assert "python -m src.cli.reindex" in state.ingestion_refusal


def test_model_mismatch_of_the_same_dimension_blocks_ingestion_and_names_both_models():
    state = _check(_opensearch(1024, model="BAAI/bge-m3"), model="mxbai-embed-large")
    assert state.status == "mismatch" and not state.vector_search_enabled
    assert (state.configured_model, state.indexed_model) == ("mxbai-embed-large", "BAAI/bge-m3")
    message = state.ingestion_refusal
    assert "BAAI/bge-m3" in message and "mxbai-embed-large" in message
    assert "ragctl models reindex" in message and "--re-embed" in message


def test_an_unrecorded_index_whose_chunks_agree_adopts_the_configured_model():
    client = _opensearch(1024, model=None, labels={"BAAI/bge-m3": 12})
    state = _check(client)
    assert state.status == "ok"
    client.record_embedding_identity.assert_called_once_with("BAAI/bge-m3", 1024, "huggingface")


def test_an_unrecorded_index_whose_chunks_disagree_is_unverified_but_not_blocked():
    client = _opensearch(1024, model=None, labels={"old-model": 3})
    state = _check(client)
    assert state.status == "unverified" and state.ingestion_refusal is None and state.vector_search_enabled
    assert "old-model" in state.message
    client.record_embedding_identity.assert_not_called()


def test_unreachable_opensearch_sets_no_guard():
    client = _opensearch(None)
    client.get_index_embedding_identity.side_effect = RuntimeError("down")
    state = _check(client, dimension=768)
    assert state.ingestion_refusal is None and state.vector_search_enabled


def test_the_identity_is_read_from_the_mapping_meta():
    client = OpenSearchClient(host="http://localhost:9200", settings=Settings())
    client.client = MagicMock()
    client.client.indices.get_mapping.return_value = {
        "rag-documents-chunks-v2": {
            "mappings": {
                "_meta": {"embedding": {"model": "m", "dimension": 8, "provider": "ollama"}},
                "properties": {"embedding": {"dimension": 8}},
            }
        }
    }
    assert client.get_index_embedding_identity() == IndexEmbeddingIdentity(8, "m", "ollama")
    client.client.indices.get_mapping.return_value = {"old": {"mappings": {"properties": {"embedding": {"dimension": 8}}}}}
    assert client.get_index_embedding_identity() == IndexEmbeddingIdentity(8, None, None)


def test_with_vector_search_disabled_every_search_runs_on_keywords_only():
    from tests.opensearch_fakes import FilteringIndex

    client = OpenSearchClient(host="http://localhost:9200", settings=Settings())
    client.client = FilteringIndex()
    client.client.add({"chunk_text": "alpha", "knowledge_base_id": "kb-1"})
    client.vector_search_enabled = False

    hybrid = client.search_unified("alpha", query_embedding=[0.1] * 1024, knowledge_base_ids=["kb-1"])
    passages = client.search_attachment_passages("alpha", [0.1] * 1024, "user-1", "conv-1")
    vector = client.search_chunks_vector([0.1] * 1024, knowledge_base_ids=["kb-1"])

    assert hybrid["total"] == 1 and vector["hits"] == [] and passages["hits"] == []
    sent = [str(query) for query in client.client.queries]
    assert len(sent) == 2 and not any("knn" in query or "hybrid" in query for query in sent)
