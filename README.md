# Enterprise Local RAG

[![CI](https://github.com/0792211827/Enterprise-LOCAL-RAG/actions/workflows/ci.yml/badge.svg)](https://github.com/0792211827/Enterprise-LOCAL-RAG/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/0792211827/Enterprise-LOCAL-RAG)](https://github.com/0792211827/Enterprise-LOCAL-RAG/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A self-hosted, **local-first** RAG platform for the enterprise. Ingest your
documents, search them with hybrid retrieval, and answer questions with your own
models, all inside your network with **no external AI APIs**.

## Features

- **Document ingestion**: PDF, Office, text and web pages, parsed with Docling and section-aware chunking
- **Hybrid retrieval**: BM25 + vector search fused with Reciprocal Rank Fusion, optional reranking
- **RAG and agentic RAG**: streamed answers with citations, plus a LangGraph agent with query rewriting and guardrails
- **OpenAI-compatible API**: `POST /v1/chat/completions` with per-application API keys, so stock OpenAI SDKs work
- **Employee chat and admin UI**: Next.js app for chatting and for managing knowledge bases, applications and providers
- **Enterprise controls**: SSO (JWT or trusted proxy), roles, per-knowledge-base grants, document restrictions, audit log
- **Pluggable models**: Ollama, llama.cpp or any OpenAI-compatible endpoint, never on the app host
- **Operations**: connectors (file share, S3), OpenTelemetry with Grafana dashboards, evaluation harness

Every enterprise feature is **off by default**.

## Architecture

```
                ┌──────────────────────────┐
                │ Web UI (Next.js)  :3001  │  chat · admin · audit
                └────────────┬─────────────┘
                             │
                ┌────────────▼─────────────┐
                │ API (FastAPI)     :8000  │  ingest · search · RAG · agentic RAG
                └──┬────────┬────────┬─────┘
                   │        │        │
          ┌────────▼──┐ ┌───▼──────┐ ┌▼───────┐ ┌─────────┐
          │PostgreSQL │ │OpenSearch│ │ Ollama │ │  Redis  │
          │ metadata  │ │  hybrid  │ │ models │ │  cache  │
          └───────────┘ └──────────┘ └────────┘ └─────────┘
```

## Quick start

**Requirements:** Docker with Compose. For local development also
[`uv`](https://github.com/astral-sh/uv) and Node.js 20+.

```bash
cp .env.example .env                              # defaults work out of the box
make start                                        # build and start the stack
docker exec -it rag-ollama ollama pull llama3.2:1b  # first run only
make health
```

| Service | URL |
|---------|-----|
| Web UI | http://localhost:3001 |
| API | http://localhost:8000 |
| API docs (OpenAPI) | http://localhost:8000/docs |
| OpenSearch Dashboards | http://localhost:5601 |

### Use it from an OpenAI client

Create an application and an API key in the admin UI, then:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-...")
reply = client.chat.completions.create(
    model="<application-slug>",
    messages=[{"role": "user", "content": "What is our travel policy?"}],
)
print(reply.choices[0].message.content)
```

## Production deployment

One command on an Ubuntu VM installs the packaged stack (Caddy, HTTPS, optional
Keycloak, backups, upgrades via `ragctl`):

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash
```

See the [production guide](docs/deployment/production.md) and the
[Model host guide](docs/deployment/model-host.md).

## Documentation

| Topic | |
|-------|---|
| [Configuration](docs/configuration.md) | Environment settings; `.env.example` documents every variable |
| [API overview](docs/api.md) | Route map; full reference at `/docs` |
| [Authentication and access control](docs/authentication.md) | SSO, roles, grants, document restrictions, API keys, UI sign-in |
| [Audit log](docs/audit-log.md) | What is recorded, querying, export, retention |
| [Employee chat](docs/chat.md) | Conversations, context budget, attachments, rate limits |
| [Document ingestion](docs/document-ingestion.md) | Supported types, parsing, images, URLs |
| [Connectors](docs/connectors.md) | Mirror a file share or S3 bucket into a knowledge base |
| [Evaluation](docs/evaluation.md) | Score applications against a golden set |
| [Telemetry](docs/telemetry.md) | Metrics, traces, Grafana dashboards and alerts |
| [Inference backends](docs/deployment/inference-backends.md) | Supported LLM servers and reranking |
| [Production deployment](docs/deployment/production.md) | Install, upgrade, backup with `ragctl` |
| [Hardening the dev stack](docs/deployment/hardening.md) | Running `compose.yml` behind your own proxy |
| [Development](docs/development.md) | Make targets, frontend, tests |
| [Architecture decisions](docs/adr/) | ADRs ([more](docs/decisions/)) |

## Development

```bash
make install    # Python + frontend dependencies, .env from .env.example
make app        # datastores in Docker, backend and frontend on the host with reload
make test       # backend tests
make lint       # ruff + mypy
cd frontend && npm run build && npm run test:e2e   # frontend type check and browser tests
```

See [docs/development.md](docs/development.md) for every Make target and the test setup.

## Project structure

```
backend/     FastAPI service: routers → services → repositories (Python 3.12, uv)
frontend/    Next.js 14 web UI: chat and admin
deploy/      Production install script, ragctl, production compose, Model host
telemetry/   OpenTelemetry Collector, Prometheus, Tempo and Grafana config
evals/       Golden sets for evaluation
docs/        Guides and architecture decisions
```

## License

[MIT](LICENSE)
