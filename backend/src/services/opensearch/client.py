"""Unified OpenSearch client supporting both simple BM25 and hybrid search."""

import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from opensearchpy import OpenSearch, Transport
from opensearchpy.exceptions import RequestError
from src.config import Settings
from src.services.telemetry import current_telemetry

from .index_config_hybrid import (
    ADDITIVE_FIELDS,
    HYBRID_RRF_PIPELINE,
    KNN_ENGINE,
    META_EMBEDDING_KEY,
    build_chunks_mapping,
    embedding_meta,
)
from .query_builder import NOT_IN_A_PARTITION, NOT_STAGED, RESTRICTION_FIELD, QueryBuilder, partition_filters, restriction_filter

logger = logging.getLogger(__name__)


# New chunk indices use the lucene k-NN engine (see index_config_hybrid.py), which filters *before* it searches:
# the filter goes inside the knn clause and k neighbours come back however narrow the scope.
#
# An index built before ADR-0001 still uses nmslib, which only *post*-filters: ANN returns the global top-k
# first, then a filter wrapped around it discards everything outside the scope, so a narrow search can come back
# short. Until ``python -m src.cli.reindex`` has moved the index, oversampling k keeps enough candidates alive.
KNN_FILTER_OVERSAMPLE = 10
KNN_MAX_CANDIDATES = 1000
KNN_ENGINE_RECHECK_SECONDS = 60.0  # how long a read of the index's engine is trusted (a reindex swaps it live)


def scope_matches_nothing(knowledge_base_ids: Optional[List[str]]) -> bool:
    """True when a caller asked for an empty knowledge-base scope.

    ``None`` means unscoped (search everything); an empty list means "none of
    them". The two used to be indistinguishable -- both are falsy, so an empty
    scope silently became a global search. Returning no results instead makes
    the unsafe reading impossible: a permission check that resolves to "no
    knowledge bases" can never widen into "all knowledge bases".
    """
    return knowledge_base_ids is not None and len(knowledge_base_ids) == 0


NO_RESULTS: Dict[str, Any] = {"total": 0, "hits": []}


def knn_k(size: int, filter_clause: Any) -> int:
    """Return the k to request from ANN, oversampling when post-filtering."""
    if not filter_clause:
        return size
    return min(size * KNN_FILTER_OVERSAMPLE, KNN_MAX_CANDIDATES)


@dataclass(frozen=True)
class IndexEmbeddingIdentity:
    """What the live chunk index says about its vectors: the mapping's dimension and the model its ``_meta`` records.

    ``model`` is None for an index built before the model was recorded.
    """

    dimension: Optional[int]
    model: Optional[str] = None
    provider: Optional[str] = None


class TimedTransport(Transport):
    """Every call to the cluster goes through here, so each is timed and counted once, whatever method made it."""

    def perform_request(self, *args: Any, **kwargs: Any) -> Any:
        with current_telemetry().dependency("opensearch"):
            return super().perform_request(*args, **kwargs)


class OpenSearchClient:
    """OpenSearch client supporting BM25 and hybrid search with native RRF."""

    _engine: Optional[str] = None
    _engine_read_at: Optional[float] = None
    # False while the index's vectors come from another embedding model than the configured one (set at startup from
    # ``dimension_guard.check_index_embeddings``): every search then runs on keywords (BM25) alone.
    vector_search_enabled: bool = True

    def __init__(self, host: str, settings: Settings):
        self.host = host
        self.settings = settings
        self.index_name = f"{settings.opensearch.index_name}-{settings.opensearch.chunk_index_suffix}"

        self.client = OpenSearch(
            hosts=[host],
            transport_class=TimedTransport,
            use_ssl=False,
            verify_certs=False,
            ssl_show_warn=False,
        )

        logger.info(f"OpenSearch client initialized with host: {host}")

    def health_check(self) -> bool:
        """Check if OpenSearch cluster is healthy."""
        try:
            health = self.client.cluster.health()
            return health["status"] in ["green", "yellow"]
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False

    def get_embedding_dimension(self) -> Optional[int]:
        """The vector dimension the existing chunk index was created with, or None if there is no index."""
        identity = self.get_index_embedding_identity()
        return identity.dimension if identity else None

    def get_index_embedding_identity(self) -> Optional[IndexEmbeddingIdentity]:
        """The dimension and recorded embedding model of the existing chunk index, or None if there is no index."""
        if not self.client.indices.exists(index=self.index_name):
            return None
        mapping = self.client.indices.get_mapping(index=self.index_name)
        # An alias may resolve to a differently named index; take the first.
        mappings = next(iter(mapping.values()))["mappings"]
        dimension = mappings.get("properties", {}).get("embedding", {}).get("dimension")
        recorded = (mappings.get("_meta") or {}).get(META_EMBEDDING_KEY) or {}
        return IndexEmbeddingIdentity(
            dimension=int(dimension) if dimension is not None else None,
            model=recorded.get("model") or None,
            provider=recorded.get("provider") or None,
        )

    def record_embedding_identity(self, model: str, dimension: int, provider: Optional[str] = None) -> None:
        """Record in the chunk index's ``_meta`` that its vectors come from ``model``."""
        self.client.indices.put_mapping(index=self.index_name, body={"_meta": embedding_meta(model, dimension, provider)})

    def chunk_embedding_models(self, limit: int = 20) -> Dict[str, int]:
        """How many chunks carry each ``embedding_model`` label (chunks without one are not counted)."""
        response = self.client.search(
            index=self.index_name,
            body={"size": 0, "aggs": {"models": {"terms": {"field": "embedding_model", "size": limit}}}},
        )
        buckets = response.get("aggregations", {}).get("models", {}).get("buckets", [])
        return {bucket["key"]: bucket["doc_count"] for bucket in buckets}

    def knn_engine(self) -> Optional[str]:
        """The k-NN engine of the live chunk index, or None when unknown (no index yet, cluster unreachable)."""
        now = time.monotonic()
        if self._engine_read_at is None or now - self._engine_read_at > KNN_ENGINE_RECHECK_SECONDS:
            try:
                mapping = self.client.indices.get_mapping(index=self.index_name)
                properties = next(iter(mapping.values()))["mappings"]["properties"]
                engine = properties.get("embedding", {}).get("method", {}).get("engine")
            except Exception:  # noqa: BLE001 - unknown means the filter-around-knn form, which every engine accepts
                engine = None
            self._engine, self._engine_read_at = engine, now
        return self._engine

    def _knn_query(self, vector: List[float], k: int, filters: List[Dict[str, Any]], must_not: List[Dict[str, Any]]):
        """A kNN clause restricted by ``filters`` and ``must_not``, in the form the index's engine filters correctly.

        :param k: neighbours wanted; widened here when the engine can only post-filter.
        """
        if not filters and not must_not:
            return {"knn": {"embedding": {"vector": vector, "k": k}}}
        restriction = {"bool": {**({"filter": filters} if filters else {}), **({"must_not": must_not} if must_not else {})}}
        if self.knn_engine() == KNN_ENGINE:
            return {"knn": {"embedding": {"vector": vector, "k": k, "filter": restriction}}}
        wide = min(k * KNN_FILTER_OVERSAMPLE, KNN_MAX_CANDIDATES)
        return {"bool": {"must": [{"knn": {"embedding": {"vector": vector, "k": wide}}}], **restriction["bool"]}}

    def get_index_stats(self) -> Dict[str, Any]:
        """Get statistics for the hybrid index."""
        try:
            if not self.client.indices.exists(index=self.index_name):
                return {"index_name": self.index_name, "exists": False, "document_count": 0}

            stats_response = self.client.indices.stats(index=self.index_name)
            # Keyed by the physical index, which is not the alias the platform knows the index by.
            index_stats = next(iter(stats_response["indices"].values()))["total"]

            return {
                "index_name": self.index_name,
                "exists": True,
                "document_count": index_stats["docs"]["count"],
                "deleted_count": index_stats["docs"]["deleted"],
                "size_in_bytes": index_stats["store"]["size_in_bytes"],
            }

        except Exception as e:
            logger.error(f"Error getting index stats: {e}")
            return {"index_name": self.index_name, "exists": False, "document_count": 0, "error": str(e)}

    def setup_indices(self, force: bool = False) -> Dict[str, bool]:
        """Setup the hybrid search index and RRF pipeline."""
        results = {}
        results["hybrid_index"] = self._create_hybrid_index(force)
        self.ensure_additive_fields()
        results["rrf_pipeline"] = self._create_rrf_pipeline(force)
        return results

    def ensure_additive_fields(self) -> None:
        """Add to an existing index the mapping fields introduced after it was built; a no-op when it has them all."""
        try:
            mapping = self.client.indices.get_mapping(index=self.index_name)
            present = next(iter(mapping.values()))["mappings"]["properties"]
            missing = {name: spec for name, spec in ADDITIVE_FIELDS.items() if name not in present}
            if missing:
                self.client.indices.put_mapping(index=self.index_name, body={"properties": missing})
                logger.info("Added fields %s to the chunk index mapping", sorted(missing))
        except Exception as e:
            logger.error(f"Could not add the additive fields to the chunk index mapping: {e}")

    def _create_hybrid_index(self, force: bool = False) -> bool:
        """Create hybrid index for all search types (BM25, vector, hybrid).

        :param force: If True, recreate index even if it exists
        :returns: True if created, False if already exists
        """
        try:
            if force and self.client.indices.exists(index=self.index_name):
                # After a reindex the name is an alias, which cannot itself be deleted: delete what it points at.
                if self.client.indices.exists_alias(name=self.index_name):
                    for concrete in list(self.client.indices.get_alias(name=self.index_name)):
                        self.client.indices.delete(index=concrete)
                else:
                    self.client.indices.delete(index=self.index_name)
                logger.info(f"Deleted existing hybrid index: {self.index_name}")

            if not self.client.indices.exists(index=self.index_name):
                embedding = self.settings.embedding
                meta = embedding_meta(embedding.model, embedding.dimension, embedding.provider)
                try:
                    self.client.indices.create(index=self.index_name, body=build_chunks_mapping(embedding.dimension, meta))
                except RequestError as e:
                    # Another process (the API or the connector, both starting on a fresh volume) created it first.
                    if e.error != "resource_already_exists_exception":
                        raise
                    logger.info(f"Hybrid index was created concurrently: {self.index_name}")
                    return False
                logger.info(f"Created hybrid index: {self.index_name}")
                return True

            logger.info(f"Hybrid index already exists: {self.index_name}")
            return False

        except Exception as e:
            logger.error(f"Error creating hybrid index: {e}")
            raise

    def _create_rrf_pipeline(self, force: bool = False) -> bool:
        """Create RRF search pipeline for native hybrid search.

        :param force: If True, recreate pipeline even if it exists
        :returns: True if created, False if already exists
        """
        try:
            pipeline_id = HYBRID_RRF_PIPELINE["id"]

            if force:
                try:
                    self.client.ingest.get_pipeline(id=pipeline_id)
                    self.client.ingest.delete_pipeline(id=pipeline_id)
                    logger.info(f"Deleted existing RRF pipeline: {pipeline_id}")
                except Exception:
                    pass

            try:
                self.client.ingest.get_pipeline(id=pipeline_id)
                logger.info(f"RRF pipeline already exists: {pipeline_id}")
                return False
            except Exception:
                pass
            pipeline_body = {
                "description": HYBRID_RRF_PIPELINE["description"],
                "phase_results_processors": HYBRID_RRF_PIPELINE["phase_results_processors"],
            }

            self.client.transport.perform_request("PUT", f"/_search/pipeline/{pipeline_id}", body=pipeline_body)

            logger.info(f"Created RRF search pipeline: {pipeline_id}")
            return True

        except Exception as e:
            logger.error(f"Error creating RRF pipeline: {e}")
            raise

    def search_papers(
        self, query: str, size: int = 10, from_: int = 0, categories: Optional[List[str]] = None, latest: bool = True
    ) -> Dict[str, Any]:
        """BM25 search for papers."""
        return self._search_bm25_only(query=query, size=size, from_=from_, categories=categories, latest=latest)

    def search_chunks_vector(
        self,
        query_embedding: List[float],
        size: int = 10,
        categories: Optional[List[str]] = None,
        knowledge_base_ids: Optional[List[str]] = None,
        principal_keys: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Pure vector search on chunks.

        :param query_embedding: Query embedding vector
        :param size: Number of results
        :param categories: Optional category filter
        :param knowledge_base_ids: Restrict results to these knowledge bases
        :param principal_keys: the caller's Principals; Documents restricted to none of them are excluded
            (``None``: no Document is hidden)
        :returns: Search results
        """
        if scope_matches_nothing(knowledge_base_ids):
            return dict(NO_RESULTS, hits=[])
        if not self.vector_search_enabled:
            # Without query text there is no keyword search to fall back to; nearest neighbours from another
            # model's vectors would be noise, so none are returned.
            logger.warning("Vector search skipped: the chunk index was built with another embedding model")
            return dict(NO_RESULTS, hits=[])
        try:
            # Build filter
            filter_clause = []
            if categories:
                filter_clause.append({"terms": {"categories": categories}})
            if knowledge_base_ids:
                filter_clause.append({"terms": {"knowledge_base_id": knowledge_base_ids}})
            restriction = restriction_filter(principal_keys)
            if restriction is not None:
                filter_clause.append(restriction)

            search_body = {
                "size": size,
                "query": self._knn_query(query_embedding, size, filter_clause, [NOT_STAGED, NOT_IN_A_PARTITION]),
                "_source": {"excludes": ["embedding"]},
            }

            response = self.client.search(index=self.index_name, body=search_body)

            results = {"total": response["hits"]["total"]["value"], "hits": []}

            for hit in response["hits"]["hits"]:
                chunk = hit["_source"]
                chunk["score"] = hit["_score"]
                chunk["chunk_id"] = hit["_id"]
                results["hits"].append(chunk)

            return results

        except Exception as e:
            logger.error(f"Vector search error: {e}")
            return {"total": 0, "hits": []}

    def search_unified(
        self,
        query: str,
        query_embedding: Optional[List[float]] = None,
        size: int = 10,
        from_: int = 0,
        categories: Optional[List[str]] = None,
        latest: bool = False,
        use_hybrid: bool = True,
        min_score: float = 0.0,
        knowledge_base_ids: Optional[List[str]] = None,
        principal_keys: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Unified search method supporting BM25, vector, and hybrid modes.

        :param query: Text query for search
        :param query_embedding: Optional embedding for vector/hybrid search
        :param size: Number of results to return
        :param from_: Offset for pagination
        :param categories: Optional category filter
        :param latest: Sort by date instead of relevance
        :param use_hybrid: If True and embedding provided, use hybrid search
        :param min_score: Minimum score threshold
        :param knowledge_base_ids: Restrict results to these knowledge bases
        :param principal_keys: the caller's Principals; Documents restricted to none of them are excluded
            (``None``: no Document is hidden)
        :returns: Search results
        """
        if scope_matches_nothing(knowledge_base_ids):
            return dict(NO_RESULTS, hits=[])
        try:
            # If no embedding provided or hybrid disabled, use BM25 only
            if not query_embedding or not use_hybrid:
                return self._search_bm25_only(
                    query=query,
                    size=size,
                    from_=from_,
                    categories=categories,
                    latest=latest,
                    knowledge_base_ids=knowledge_base_ids,
                    principal_keys=principal_keys,
                )

            # Use native OpenSearch hybrid search with RRF pipeline
            return self._search_hybrid_native(
                query=query,
                query_embedding=query_embedding,
                size=size,
                categories=categories,
                min_score=min_score,
                knowledge_base_ids=knowledge_base_ids,
                principal_keys=principal_keys,
            )

        except Exception as e:
            logger.error(f"Unified search error: {e}")
            return {"total": 0, "hits": []}

    def _search_bm25_only(
        self,
        query: str,
        size: int,
        from_: int,
        categories: Optional[List[str]],
        latest: bool,
        knowledge_base_ids: Optional[List[str]] = None,
        principal_keys: Optional[Iterable[str]] = None,
        partition: Optional[Tuple[str, str]] = None,
    ) -> Dict[str, Any]:
        """Pure BM25 search implementation."""
        builder = QueryBuilder(
            query=query,
            size=size,
            from_=from_,
            categories=categories,
            latest_papers=latest,
            search_chunks=True,  # Enable chunk search mode
            knowledge_base_ids=knowledge_base_ids,
            partition=partition,
            principal_keys=principal_keys,
        )
        search_body = builder.build()

        response = self.client.search(index=self.index_name, body=search_body)

        results = {"total": response["hits"]["total"]["value"], "hits": []}

        for hit in response["hits"]["hits"]:
            chunk = hit["_source"]
            chunk["score"] = hit["_score"]
            chunk["chunk_id"] = hit["_id"]

            if "highlight" in hit:
                chunk["highlights"] = hit["highlight"]

            results["hits"].append(chunk)

        logger.info(f"BM25 search for '{query[:50]}...' returned {results['total']} results")
        return results

    def _search_hybrid_native(
        self,
        query: str,
        query_embedding: List[float],
        size: int,
        categories: Optional[List[str]],
        min_score: float,
        knowledge_base_ids: Optional[List[str]] = None,
        partition: Optional[Tuple[str, str]] = None,
        principal_keys: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Native OpenSearch hybrid search with RRF pipeline.

        :param partition: ``(owner_subject, conversation_id)`` to search that Conversation's private partition
            instead of the Knowledge Bases (which never include partition chunks).

        While ``vector_search_enabled`` is off the kNN leg is dropped and the same scope is searched by keywords alone.
        """
        if not self.vector_search_enabled:
            return self._search_bm25_only(
                query=query,
                size=size,
                from_=0,
                categories=categories,
                latest=False,
                knowledge_base_ids=knowledge_base_ids,
                principal_keys=principal_keys,
                partition=partition,
            )
        builder = QueryBuilder(
            query=query,
            size=size * 2,
            from_=0,
            categories=categories,
            latest_papers=False,
            search_chunks=True,
            knowledge_base_ids=knowledge_base_ids,
            partition=partition,
            principal_keys=principal_keys,
        )
        bm25_search_body = builder.build()

        bm25_query = bm25_search_body["query"]

        # RRF fuses two independent legs. The BM25 leg is filtered by the query
        # builder, but the kNN leg is raw -- without the same filter, chunks from
        # other knowledge bases still surface through the vector side.
        kb_filter = [{"terms": {"knowledge_base_id": knowledge_base_ids}}] if knowledge_base_ids else []
        restriction = restriction_filter(principal_keys)
        if restriction is not None:
            kb_filter.append(restriction)
        if partition is not None:
            knn_query = self._knn_query(query_embedding, size * 2, partition_filters(*partition), [])
        else:
            knn_query = self._knn_query(query_embedding, size * 2, kb_filter, [NOT_STAGED, NOT_IN_A_PARTITION])

        hybrid_query = {"hybrid": {"queries": [bm25_query, knn_query]}}

        search_body = {
            "size": size,
            "query": hybrid_query,
            "_source": bm25_search_body["_source"],
            "highlight": bm25_search_body["highlight"],
        }

        # Execute search with RRF pipeline
        response = self.client.search(
            index=self.index_name, body=search_body, params={"search_pipeline": HYBRID_RRF_PIPELINE["id"]}
        )

        results = {"total": response["hits"]["total"]["value"], "hits": []}

        for hit in response["hits"]["hits"]:
            if hit["_score"] < min_score:
                continue

            chunk = hit["_source"]
            chunk["score"] = hit["_score"]
            chunk["chunk_id"] = hit["_id"]

            if "highlight" in hit:
                chunk["highlights"] = hit["highlight"]

            results["hits"].append(chunk)

        results["total"] = len(results["hits"])
        logger.info(f"Native hybrid search for '{query[:50]}...' returned {results['total']} results")
        return results

    def search_chunks_hybrid(
        self,
        query: str,
        query_embedding: List[float],
        size: int = 10,
        categories: Optional[List[str]] = None,
        min_score: float = 0.0,
        knowledge_base_ids: Optional[List[str]] = None,
        principal_keys: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Hybrid search combining BM25 and vector similarity using native RRF."""
        if scope_matches_nothing(knowledge_base_ids):
            return dict(NO_RESULTS, hits=[])
        return self._search_hybrid_native(
            query=query,
            query_embedding=query_embedding,
            size=size,
            categories=categories,
            min_score=min_score,
            knowledge_base_ids=knowledge_base_ids,
            principal_keys=principal_keys,
        )

    def search_attachment_passages(
        self, query: str, query_embedding: List[float], owner_subject: str, conversation_id: str, size: int = 5
    ) -> Dict[str, Any]:
        """Passages of one Conversation's large Attachments, found by hybrid search inside its private partition.

        Both the owner and the Conversation are required and both are filtered on; nothing else is ever searched.

        :raises ValueError: if either is missing (a search that dropped a filter would widen, so none is run).
        """
        partition_filters(owner_subject, conversation_id)
        try:
            return self._search_hybrid_native(
                query=query,
                query_embedding=query_embedding,
                size=size,
                categories=None,
                min_score=0.0,
                partition=(owner_subject, conversation_id),
            )
        except Exception as e:
            logger.error(f"Attachment passage search error: {e}")
            return {"total": 0, "hits": []}

    def set_document_restrictions(self, document_id: str, principal_keys: Iterable[str]) -> int:
        """Rewrite the restriction Principals on every chunk of a Document, in place (no re-ingestion). No keys clears them.

        Unlike the best-effort Document delete, a failure is raised: the caller must not report a restriction in force
        that the index does not hold.

        :returns: how many chunks were updated
        """
        keys = sorted(set(principal_keys))
        script = (
            f"ctx._source.{RESTRICTION_FIELD} = params.keys"
            if keys
            else f"ctx._source.remove('{RESTRICTION_FIELD}')"
        )
        response = self.client.update_by_query(
            index=self.index_name,
            body={
                "query": {"term": {"document_id": document_id}},
                "script": {"source": script, "lang": "painless", "params": {"keys": keys}},
            },
            refresh=True,
        )
        # A version conflict (a chunk rewritten while this ran) would leave it with the old keys, so it is a failure.
        if response.get("failures") or response.get("version_conflicts"):
            raise RuntimeError(f"restricting the chunks of document {document_id} failed: {response['failures'][:1]}")
        return response.get("updated", 0)

    def delete_attachment_chunks(self, conversation_id: str, attachment_id: Optional[str] = None) -> int:
        """Remove a Conversation's partition chunks (or one Attachment's). Unlike the best-effort Document delete, a
        failure is raised: the caller must not report the data gone when it is not.

        :returns: how many chunks were removed
        """
        if not conversation_id:
            raise ValueError("deleting partition chunks needs a Conversation")
        filters: List[Dict[str, Any]] = [{"term": {"conversation_id": conversation_id}}]
        if attachment_id:
            filters.append({"term": {"attachment_id": attachment_id}})
        response = self.client.delete_by_query(index=self.index_name, body={"query": {"bool": {"filter": filters}}}, refresh=True)
        return response.get("deleted", 0)

    def index_chunk(self, chunk_data: Dict[str, Any], embedding: List[float]) -> bool:
        """Index a single chunk with its embedding.

        :param chunk_data: Chunk data dictionary
        :param embedding: Embedding vector
        :returns: True if successful
        """
        try:
            chunk_data["embedding"] = embedding

            response = self.client.index(index=self.index_name, body=chunk_data, refresh=True)

            return response["result"] in ["created", "updated"]

        except Exception as e:
            logger.error(f"Error indexing chunk: {e}")
            return False

    def bulk_index_chunks(self, chunks: List[Dict[str, Any]]) -> Dict[str, int]:
        """Bulk index multiple chunks with embeddings.

        :param chunks: List of dicts with 'chunk_data' and 'embedding'
        :returns: Statistics
        """
        from opensearchpy import helpers

        try:
            actions = []
            for chunk in chunks:
                chunk_data = chunk["chunk_data"].copy()
                chunk_data["embedding"] = chunk["embedding"]

                action = {"_index": self.index_name, "_source": chunk_data}
                actions.append(action)

            success, failed = helpers.bulk(self.client, actions, refresh=True)

            logger.info(f"Bulk indexed {success} chunks, {len(failed)} failed")
            return {"success": success, "failed": len(failed)}

        except Exception as e:
            logger.error(f"Bulk chunk indexing error: {e}")
            raise

    def delete_document_chunks(self, document_id: str) -> bool:
        """Delete all chunks for a specific document.

        :param document_id: Identifier of the source document
        :returns: True if deletion was successful
        """
        try:
            response = self.client.delete_by_query(
                index=self.index_name, body={"query": {"term": {"document_id": document_id}}}, refresh=True
            )

            deleted = response.get("deleted", 0)
            logger.info(f"Deleted {deleted} chunks for document {document_id}")
            return deleted > 0

        except Exception as e:
            logger.error(f"Error deleting chunks: {e}")
            return False

    def purge_document_chunks(self, document_id: str) -> int:
        """Remove every chunk of a Document from the index. Unlike the best-effort ``delete_document_chunks``, a
        failure is raised: a withdrawn Document must not stay answerable because the index was unreachable.

        :returns: how many chunks were removed
        """
        response = self.client.delete_by_query(
            index=self.index_name, body={"query": {"term": {"document_id": document_id}}}, refresh=True
        )
        return response.get("deleted", 0)

    def purge_knowledge_base_chunks(self, knowledge_base_id: str) -> int:
        """Remove every chunk of a Knowledge Base from the index; a failure is raised (see ``purge_document_chunks``)."""
        response = self.client.delete_by_query(
            index=self.index_name, body={"query": {"term": {"knowledge_base_id": knowledge_base_id}}}, refresh=True
        )
        return response.get("deleted", 0)

    def purge_revision_chunks(self, document_id: str, revision: str) -> int:
        """Remove the chunks of one revision of a Document (a replacement that failed or was interrupted)."""
        response = self.client.delete_by_query(
            index=self.index_name,
            body={"query": {"bool": {"filter": [{"term": {"document_id": document_id}}, {"term": {"revision": revision}}]}}},
            refresh=True,
        )
        return response.get("deleted", 0)

    def activate_revision(self, document_id: str, revision: str) -> None:
        """Make ``revision`` visible to search by clearing ``staged`` on its chunks. A failure is raised."""
        response = self.client.update_by_query(
            index=self.index_name,
            body={
                "query": {"bool": {"filter": [{"term": {"document_id": document_id}}, {"term": {"revision": revision}}]}},
                "script": {"source": "ctx._source.remove('staged')", "lang": "painless"},
            },
            refresh=True,
        )
        if response.get("failures") or response.get("version_conflicts"):
            raise RuntimeError(f"activating revision {revision} of document {document_id} failed: {response['failures'][:1]}")

    def purge_superseded(self, document_id: str, revision: str) -> int:
        """Remove every chunk of the Document that is not of ``revision`` (those indexed before revisions have none)."""
        response = self.client.delete_by_query(
            index=self.index_name,
            body={"query": {"bool": {"filter": [{"term": {"document_id": document_id}}], "must_not": [{"term": {"revision": revision}}]}}},
            refresh=True,
        )
        return response.get("deleted", 0)

    def count_chunks(self, *, document_id: Optional[str] = None, knowledge_base_id: Optional[str] = None) -> int:
        """How many chunks of a Document or Knowledge Base the index holds, staged ones included (used to verify a delete)."""
        field, value = ("document_id", document_id) if document_id else ("knowledge_base_id", knowledge_base_id)
        response = self.client.count(index=self.index_name, body={"query": {"term": {field: value}}})
        return response.get("count", 0)

    def get_chunks_by_document(self, document_id: str) -> List[Dict[str, Any]]:
        """Get all chunks for a specific document.

        :param document_id: Identifier of the source document
        :returns: List of chunks sorted by chunk_index
        """
        try:
            search_body = {
                "query": {"term": {"document_id": document_id}},
                "size": 1000,
                "sort": [{"chunk_index": "asc"}],
                "_source": {"excludes": ["embedding"]},
            }

            response = self.client.search(index=self.index_name, body=search_body)

            chunks = []
            for hit in response["hits"]["hits"]:
                chunk = hit["_source"]
                chunk["chunk_id"] = hit["_id"]
                chunks.append(chunk)

            return chunks

        except Exception as e:
            logger.error(f"Error getting chunks: {e}")
            return []
