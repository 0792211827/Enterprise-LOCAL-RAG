# Configuration

All configuration is environment-driven; see `.env.example` for the full,
documented list. Key groups:

- **Embeddings** (`EMBEDDING__*`) — provider, model, dimension, device.
  `EMBEDDING__DIMENSION` is the single source of truth for the chunk index
  mapping (`OPENSEARCH__VECTOR_DIMENSION` is deprecated and only warns). If an
  existing index was built with a different dimension, startup logs an error and
  ingestion returns `409` until the index is rebuilt (`make reindex`); search and
  the rest of the API keep working. The same command moves an index built before
  the lucene engine (which filters before it searches, so a narrow scope still
  returns a full result set) onto it, and handles a change of embedding model
  (`--re-embed`). It builds `rag-documents-chunks-vN`, copies the chunks, then
  swaps the alias; it is never run implicitly, and an interrupted run resumes
  when run again. Pause ingestion while it runs. On a deployment still on a
  concrete index the old index is removed in the swap (take a snapshot first if you
  want a way back). The previous index is deleted after every swap unless you pass
  `--keep-old`: a kept index still holds chunks that are later deleted or purged
  (private Attachment chunks included), so remove it when you are done. Run the
  reindex before relying on large Attachments: on an index still on nmslib a small
  private partition is searched with the post-filtering engine and may return few
  passages.
- **LLM** (`LLM__*`) — provider, endpoint, model, timeout, max tokens. Ollama is
  the default; llama.cpp and Ollama's `/v1` are verified OpenAI-compatible
  backends, vLLM and TGI are not yet. See
  [`docs/deployment/inference-backends.md`](deployment/inference-backends.md)
  for the support matrix, opt-in overlays and what each endpoint routes through.
  Per-Application endpoints (`llm_endpoint`, with an `env:NAME` key reference) need
  no setting; `LLM__ALLOWED_ENDPOINT_HOSTS` restricts which hosts they and the
  provider test / model-listing actions may call (empty = any host). See the same doc.
- **VLM** (`VLM__*`) — optional vision-language model (off by default).
- **Reranker** (`RERANK__*`) — optional reranking endpoint that reorders retrieved
  passages before answering; a failing endpoint falls back to the original order
  and is flagged in the audit log (off by default). See
  [`docs/deployment/inference-backends.md`](deployment/inference-backends.md#reranking).
- **OpenSearch** (`OPENSEARCH__*`) — index and hybrid-search settings.
- **Chunking** (`CHUNKING__*`) — chunk size, overlap, section-based mode.
- **Retrieval** (`RETRIEVAL__*`) — how new Applications find passages (`MODE`, `TOP_K`, `SCORE_THRESHOLD`). Server-controlled: the admin UI and API neither show nor accept it, and a request that sends `retrieval_mode`, `top_k`, `score_threshold` or `default_top_k` gets `422`.
- **Uploads** (`INGESTION__*`) — document upload size cap (`MAX_UPLOAD_MB`, default
  50; larger uploads get `413`), the upload directory, and an opt-in retention for
  stale files (`make uploads-cleanup`). Stored files are named by content hash;
  nothing from the uploaded filename reaches the file system. Also the images
  described per Document (`MAX_IMAGES_PER_DOCUMENT`, default 200) and the host
  allowlist for web pages (`URL_ALLOWED_HOSTS`, empty = adding a URL is refused);
  see [`docs/document-ingestion.md`](document-ingestion.md).
- **Redis** (`REDIS__*`).
- **Authentication** (`AUTH__*`) — see below. Off by default.
- **Audit log** (`AUDIT__*`) — see [Audit logging](audit-log.md). Off by default.
- **Telemetry** (`OTEL__*`, plus `GRAFANA_ADMIN_PASSWORD` and the retention
  settings) — see [Telemetry](telemetry.md). Off by default.
