"""Detects an existing chunk index whose vectors disagree with the configured embedding model or dimension.

Changing the embedding model invalidates every stored vector (ADR-0007). Two things can disagree:

- the dimension, read from the index mapping: writing vectors of the wrong size makes every bulk request fail;
- the model, recorded in the index mapping's ``_meta`` when the index is built (and rewritten by a reindex that
  re-embeds): vectors of another model have the right size but compare as noise.

Either way ingestion is refused up front, and search falls back to keywords (BM25) only, so answers are not built
on garbage neighbours. The fix is a re-embedding reindex (``ragctl models reindex``, or
``python -m src.cli.reindex --re-embed`` in the API container); the guard clears on the next API start.

An index built before the model was recorded has no ``_meta``. It is never blocked on that alone: when the
``embedding_model`` labels on its chunks agree with the configured model (or there are none), the configuration is
recorded as the index's model; when the labels disagree the index is reported ``unverified`` and nothing is recorded,
so the warning repeats until it is re-embedded.
"""

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .index_config_hybrid import normalize_model_name

logger = logging.getLogger(__name__)

OK = "ok"
MISMATCH = "mismatch"
UNVERIFIED = "unverified"
UNKNOWN = "unknown"

FIX_COMMAND = "`ragctl models reindex` (production), or `python -m src.cli.reindex --re-embed` in the API container"


@dataclass(frozen=True)
class EmbeddingIndexState:
    """How the live chunk index's vectors relate to the configured embedding model."""

    status: str  # ok | mismatch | unverified | unknown
    configured_model: str
    configured_dimension: int
    indexed_model: Optional[str] = None
    indexed_dimension: Optional[int] = None
    message: Optional[str] = None

    @property
    def ingestion_refusal(self) -> Optional[str]:
        """Why ingestion must be refused, or None when it may run."""
        return self.message if self.status == MISMATCH else None

    @property
    def vector_search_enabled(self) -> bool:
        return self.status != MISMATCH


def check_index_embeddings(opensearch: Any, embedding: Any) -> EmbeddingIndexState:
    """Compare the live chunk index with ``embedding`` (the ``EMBEDDING__*`` settings), logging any disagreement.

    An absent index or an unreachable cluster blocks nothing: the former is created from configuration, the latter
    fails ingestion on its own.
    """
    model, dimension = embedding.model, embedding.dimension
    state = EmbeddingIndexState
    try:
        identity = opensearch.get_index_embedding_identity()
    except Exception as exc:  # noqa: BLE001 - startup must not fail on a cluster hiccup
        logger.warning("Could not read the chunk index's embedding model and dimension: %s", exc)
        return state(UNKNOWN, model, dimension, message=f"Could not read the chunk index: {exc}")
    if identity is None:
        return state(OK, model, dimension, model, dimension)

    indexed_dimension = identity.dimension if isinstance(identity.dimension, int) else None
    index = opensearch.index_name

    if indexed_dimension is not None and indexed_dimension != dimension:
        message = (
            f"Ingestion is disabled and search uses keywords (BM25) only: the chunk index '{index}' holds "
            f"{indexed_dimension}-dimension vectors (model '{identity.model or 'unrecorded'}') but EMBEDDING__DIMENSION is "
            f"{dimension} (EMBEDDING__MODEL '{model}'). Run the reindex command to rebuild the index at {dimension} "
            f"dimensions ({FIX_COMMAND}; `make reindex` locally, add --dry-run to preview), or set EMBEDDING__DIMENSION "
            f"back to {indexed_dimension}."
        )
        logger.error(message)
        return state(MISMATCH, model, dimension, identity.model, indexed_dimension, message)

    if identity.model:
        if normalize_model_name(identity.model) == normalize_model_name(model):
            return state(OK, model, dimension, identity.model, indexed_dimension)
        message = (
            f"Ingestion is disabled and search uses keywords (BM25) only: the chunk index '{index}' was built with the "
            f"embedding model '{identity.model}' but EMBEDDING__MODEL is '{model}'. Vectors of different models cannot "
            f"be compared. Re-embed the index with {FIX_COMMAND}, or set EMBEDDING__MODEL back to '{identity.model}'."
        )
        logger.error(message)
        return state(MISMATCH, model, dimension, identity.model, indexed_dimension, message)

    return _adopt_unrecorded(opensearch, embedding, indexed_dimension)


def _adopt_unrecorded(opensearch: Any, embedding: Any, indexed_dimension: Optional[int]) -> EmbeddingIndexState:
    """An index without a recorded model: record the configured one unless its chunks' labels say otherwise."""
    model, dimension = embedding.model, embedding.dimension
    try:
        labels = opensearch.chunk_embedding_models()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the chunk index's embedding_model labels: %s", exc)
        return EmbeddingIndexState(UNKNOWN, model, dimension, None, indexed_dimension, f"Could not read chunk labels: {exc}")

    others = sorted(label for label in labels if normalize_model_name(label) != normalize_model_name(model))
    if others:
        message = (
            f"The chunk index '{opensearch.index_name}' does not record its embedding model, and its chunks are labelled "
            f"{', '.join(repr(o) for o in others)} while EMBEDDING__MODEL is '{model}'. If the model really changed, "
            f"re-embed the index with {FIX_COMMAND}; until then search may return poor matches."
        )
        logger.warning(message)
        return EmbeddingIndexState(UNVERIFIED, model, dimension, ", ".join(others), indexed_dimension, message)

    try:
        opensearch.record_embedding_identity(model, dimension, getattr(embedding, "provider", None))
    except Exception as exc:  # noqa: BLE001 - recording is a convenience; the next start tries again
        logger.warning("Could not record the embedding model in the chunk index: %s", exc)
    else:
        logger.warning(
            "The chunk index '%s' did not record its embedding model; recorded the configured '%s' (%s labelled chunk(s) "
            "agree). A later change of EMBEDDING__MODEL will now be detected.",
            opensearch.index_name,
            model,
            sum(labels.values()),
        )
    return EmbeddingIndexState(OK, model, dimension, model, indexed_dimension)
