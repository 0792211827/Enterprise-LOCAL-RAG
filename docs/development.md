# Development

## Make targets

```bash
make start     # build + start all services
make install   # one-time: Python + frontend deps, .env from .env.example
make app       # dev mode: datastores in Docker, backend (reload) + frontend on the host; make app-stop to free it
make infra     # just the datastores + Ollama; then make backend / make frontend in separate terminals
make pull-model  # pull OLLAMA_MODEL (or MODEL=...) into rag-ollama
make start-hardened  # same, publishing only the API and UIs, on 127.0.0.1
make stop      # stop services
make logs      # tail logs
make health    # check API / OpenSearch / Ollama
make health-hardened # the same for a hardened stack (checks from inside the network)
make test      # run backend tests (cd backend && uv run python -m pytest)
make lint      # ruff + mypy
make frontend-dev    # frontend dev server on :3001
make frontend-build  # frontend production build + type check
make audit-purge DAYS=365  # delete audit events older than 365 days (DRY_RUN=1 to count)
make uploads-cleanup DAYS=14  # remove stale uploaded files (off unless run; DRY_RUN=1 to count)
make reindex             # rebuild the chunk index on lucene / a new embedding model, then swap the alias (DRY_RUN=1 to preview)
make connector-sync NAME=hr-share  # mirror a Connector's source folder into its Knowledge Base (ALL=1, DRY_RUN=1)
make ingest-samples      # ingest data/File Examples into a scratch Knowledge Base and report each file (URLS=1, ASK=1, CLEAN=1); not part of CI
make chat-purge DAYS=30  # delete Conversations idle for 30+ days (the API also does this daily; DRY_RUN=1 to count)
make clean     # tear down + prune
```

## Frontend

A Next.js 14 admin UI (`frontend/`) for managing knowledge bases, document
ingestion, RAG applications (with a retrieval playground), model providers
and system health, plus an audit log viewer for auditors.

It is also the employees' chat app. Each role reaches its own surface, enforced
on the server and mirrored in the UI: `querier` gets **Chat** only, `admin` the
control plane, `auditor` the audit log (a user with several roles gets each).
In Chat an employee sees only the Applications whose *every* Knowledge Base they
hold a Grant on, gets the answer streamed, and can open each citation to see the
source Document with the cited passage marked. Conversations are not stored yet.

The UI is two surfaces on shared design tokens (`frontend/src/styles/tokens.css`,
mapped in `tailwind.config.ts`, which carries no other colours): the **User UI**
(`/chat`, warm paper, reading-first, usable one-handed on a phone) and the **Admin
UI** (everything else, cool and dense, grouped Build / Operate / Review, tables
scroll inside their container on a tablet). `src/app/AppShell.tsx` picks the shell
from the caller's roles. Shared components live in `src/components/ui/`; the
specimen at `/design` shows them with the palette and type. Fonts and icons are
bundled, so nothing is fetched from a CDN.

Run with Docker (part of `make start`):

```bash
docker compose up -d frontend   # serves on http://localhost:3001
```

Local development:

```bash
cd frontend
npm install
npm run dev          # http://localhost:3001
npm run build        # production build + type check
npx playwright install chromium   # once: the browser the UI tests drive
npm run test:e2e     # builds the app (auth off and OIDC) and runs the browser tests, offline
```

The browser tests (`frontend/e2e/`) drive production builds with the API stubbed at
the HTTP boundary (`e2e/support/api-stub.ts`), so they need no running services. A
test signs in as an End user, Admin, auditor or a caller with no role. To capture
desktop, tablet and phone screenshots into `frontend/e2e/screenshots/` for design
review, run `SCREENSHOTS=1 npm run test:e2e` (the specs capture their key states as
they pass). `e2e/final-pass.spec.ts` holds the whole-app checks: landmarks, one
heading per page, no icon glyphs, no horizontal overflow, skip link, visible focus
and reduced motion.

The browser calls the API at `http://localhost:8000` in `compose.yml`. The
frontend server reads `RAG_PUBLIC_API_URL` from its environment at start-up, so
one image works on any host; left empty, the UI calls the API on its own origin
(a reverse proxy serving `/api` and `/v1`). The backend enables CORS for
`localhost:3000/3001` out of the box.

## Testing

The virtualenv lives at the repo root (`.venv`), not in `backend/`. The Make
targets handle this; when calling `uv` directly, point it there first:

```bash
cd backend
export UV_PROJECT_ENVIRONMENT=../.venv  # otherwise uv creates backend/.venv
uv sync                                 # install dependencies
uv run python -m pytest                 # run the backend test suite
uv run python -m pytest --ignore=tests/integration   # offline only
uv run python -m pytest --cov=src       # with coverage

cd frontend && npm run build            # frontend production build + type check
```

Or from the repo root: `make test`, `make frontend-build`.

## Sample-data check

`make ingest-samples` ingests the real sample folder (`data/File Examples`, git-ignored) into a scratch
Knowledge Base called *Sample data (scratch)* and prints, per file, what happened: added, replaced,
unchanged, skipped or failed, the chunk count, warnings (for example images that were not described) and
the error. A broken file (the 71-byte PPTX stub) shows as failed with its reason and never stops the run.
It is a local, opt-in check for judging ingestion quality on real documents and **is not part of CI**,
which uses small synthetic files. It runs in the `rag-api` container, so the stack must be up.

```bash
make ingest-samples                 # add new files, replace changed ones, skip unchanged ones, retry failed ones
make ingest-samples URLS=1          # also add the web links in Links.docx whose hosts are in INGESTION__URL_ALLOWED_HOSTS
make ingest-samples ASK=1           # then ask the questions in evals/sample-data-questions.yaml and print the Citations
make ingest-samples CLEAN=1         # remove the scratch Knowledge Base, its Documents, chunks and files
make ingest-samples SAMPLES=/path/to/other/folder
```

The questions file is a Golden set, so once you agree with the Citations it prints you can add
`expected` content and run it with `make eval` against an Application attached to the scratch
Knowledge Base ([`docs/evaluation.md`](evaluation.md)). The exit status is 0 when the run
finished, whatever failed in it; 2 means it could not be made (no such folder, index needs `make reindex`).
