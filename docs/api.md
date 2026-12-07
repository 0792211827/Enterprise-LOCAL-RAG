# API overview

All application routes are served under `/api/v1`, except the
OpenAI-compatible endpoint, which is mounted at bare `/v1` so stock OpenAI SDK
clients work unmodified.

| Area | Route prefix |
|------|--------------|
| Health | `GET /api/v1/health` |
| Hybrid search | `/api/v1/hybrid-search` |
| Ask / Streaming RAG | `/api/v1/ask`, `/api/v1/stream` |
| Agentic RAG | `/api/v1/ask-agentic` |
| Knowledge bases | `/api/v1/knowledge-bases` |
| Documents | `/api/v1/documents`, `/api/v1/ingestion-jobs` |
| Applications | `/api/v1/applications` |
| Application API keys | `/api/v1/applications/{id}/api-keys` |
| Providers | `/api/v1/providers` |
| System | `/api/v1/system` |
| Caller identity | `GET /api/v1/auth/me` |
| Active access controls | `GET /api/v1/system/security` |
| Audit log (auditor role) | `/api/v1/audit` |
| Employee chat (querier role) | `/api/v1/chat` (applications, conversations, messages, documents) |
| Chat conversation counts (admin) | `/api/v1/chat-admin` |
| OpenAI-compatible chat | `POST /v1/chat/completions` |

Full, interactive documentation is available at `/docs`.
