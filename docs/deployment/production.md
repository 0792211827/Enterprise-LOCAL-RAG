# Production deployment

This guide installs Enterprise Local RAG on one Linux VM with a single command. The app VM runs no models. Chat and embeddings come from **Inference endpoints**: your own GPU **Model host** ([model-host.md](model-host.md)), any OpenAI-compatible server, or a cloud vendor ([ADR 0007](../adr/0007-models-are-pluggable-endpoints-never-on-the-app-host.md)).

```
 browser ──HTTPS──► app VM (this guide)                          Model host / vendor
                     Caddy ─┬─ /          admin + chat UI          ┌──────────────────┐
                            ├─ /api, /v1  API ───────────────────► │ chat model        │
                            ├─ /idp       Keycloak (optional)      │ embedding model   │
                            └─ /grafana   dashboards (optional)    └──────────────────┘
                     PostgreSQL · OpenSearch · Redis (internal only)
```

## 1. Requirements

| | Minimum | Recommended |
|---|---|---|
| App VM | 2 vCPU, **4 GB RAM**, 30 GB disk | 4 vCPU, 8 GB RAM, 60 GB+ disk |
| OS | Ubuntu 22.04 or 24.04 LTS (amd64 or arm64) | |
| Network | Ports 80 and 443 reachable by users; outbound HTTPS to ghcr.io and github.com | A DNS name pointing at the VM |
| Models | An Inference endpoint for chat and one for embeddings (they can be the same) | A Model host on a GPU VM in the same private network |

A 4 GB VM is fine for a small team (about 25 people). The installer detects 8 GB or more (or a smaller memory limit, when the system runs in a container) and gives the API and OpenSearch more memory and parallel ingestion. On a 4 GB VM it adds a 2 GB swap file.

Disk use grows with your Documents: plan for about 3× the size of the files you upload.

## 2. Set up the models first

Pick one:

- **Your own Model host (recommended, data stays in your network).** On a GPU VM, run:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash -s -- --model-host
  ```
  It prints an endpoint, an API key and the model names. Have them ready for step 3. See [model-host.md](model-host.md).
- **An OpenAI-compatible server you already run**, such as vLLM, TEI, Ollama, LiteLLM, or Azure OpenAI through LiteLLM. You need the base URL including `/v1`, a key and the model names.
- **A cloud vendor:** OpenAI, Google Gemini or Mistral. The installer has presets and asks you to confirm, because **questions and the full text of every Document then leave your network.**

## 3. Install

SSH to the app VM and run:

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash
```

The installer asks:

1. **Domain or IP.** With a domain, you get a trusted Let's Encrypt certificate automatically. The DNS record must point at the VM, and ports 80 and 443 must be open. With an IP, you get a self-signed certificate, and browsers warn about it once. HTTPS is used even on an IP because the sign-in flow (PKCE) only works in a secure context.
2. **Who signs users in.** Choose the bundled Keycloak, or your company's identity provider over OpenID Connect (see section 4).
3. **Where the chat model runs and where the embedding model runs.** It verifies both endpoints and detects the embedding dimension.
4. **Optional extras:** Telemetry dashboards and the Connector.

Then it:

- installs Docker and the Compose plugin, and caps container logs at 3 × 10 MB;
- sets up the firewall: SSH, 80 and 443 only;
- turns on automatic security updates;
- pulls the images;
- downloads the PDF parser models (about 1 GB, once);
- starts everything;
- schedules daily backups;
- writes `/opt/enterprise-rag/credentials.txt` (root only).

**Copy the backup key from that file somewhere safe.** Without it, a backup cannot be restored on another machine.

A VM below the minimum (4 GB RAM, 2 vCPU, a 30 GB disk with 20 GB free) is refused before Docker, the firewall or any setting is touched.

### Running the installer again

If the install stops part-way (for example, a model endpoint did not answer), fix the cause and run the same command again. It picks up where it left off and keeps the secrets it already generated.

Once an install has finished, running the installer again stops with "already installed". To apply the install again on purpose, for example after changing an answer, pass `--force`:

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash -s -- --force
```

A forced re-run keeps every secret, the backup key and all data. It reuses the domain or IP and the sign-in choice from the first install unless you give new ones. Unattended, set the same variables again.

### Unattended install

Set the answers as environment variables. For example:

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo \
  RAG_NONINTERACTIVE=1 RAG_YES=1 \
  RAG_DOMAIN=rag.example.com RAG_ACME_EMAIL=it@example.com \
  RAG_IDP=keycloak RAG_FIRST_ADMIN_USER=admin \
  RAG_CHAT_SOURCE=modelhost RAG_CHAT_URL=http://10.0.0.5:11435/v1 RAG_CHAT_API_KEY=... RAG_CHAT_MODEL=qwen2.5:7b \
  RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=bge-m3 \
  RAG_TELEMETRY=n RAG_CONNECTOR=n \
  bash
```

| Variable | Meaning |
|---|---|
| `RAG_VERSION` | Release to install, such as `v1.2.0`. Default: the latest. |
| `RAG_DOMAIN` / `RAG_ADDRESS` | Domain name, or IP for a self-signed certificate |
| `RAG_ACME_EMAIL` | Contact for Let's Encrypt (domain only) |
| `RAG_IDP` | `keycloak` or `external` |
| `RAG_FIRST_ADMIN_USER` | First Admin's username in Keycloak (default `admin`) |
| `RAG_OIDC_ISSUER`, `RAG_OIDC_CLIENT_ID`, `RAG_OIDC_AUDIENCE`, `RAG_OIDC_ROLES_CLAIM`, `RAG_OIDC_GROUPS_CLAIM`, `RAG_OIDC_ADMIN_ROLE`, `RAG_OIDC_USER_ROLE` | External identity provider settings |
| `RAG_CHAT_SOURCE` | `modelhost`, `openai-compatible`, `openai`, `gemini` or `mistral` |
| `RAG_CHAT_URL`, `RAG_CHAT_API_KEY`, `RAG_CHAT_MODEL` | Chat endpoint. The URL is not needed for the cloud presets. |
| `RAG_EMBED_SOURCE` | As above, or `same` to reuse the chat endpoint and key |
| `RAG_EMBED_URL`, `RAG_EMBED_API_KEY`, `RAG_EMBED_MODEL` | Embedding endpoint |
| `RAG_EMBED_DIMENSION` | Skip the automatic dimension detection |
| `RAG_TELEMETRY`, `RAG_CONNECTOR` | `y` or `n` |
| `RAG_SKIP_FIREWALL=1` | Leave the firewall alone, for example when a cloud security group is used instead |
| `RAG_HOME` | Install directory (default `/opt/enterprise-rag`) |

### Before the first release is published, or with no internet access to GHCR

`RAG_BUILD_FROM_SOURCE=1` clones the repository to `/opt/enterprise-rag/src` and builds the images on the VM. Building needs about 15 minutes and 4 GB of free RAM. `RAG_GIT_REF` selects the branch, tag or commit. `RAG_GIT_URL` names another repository for the first clone; later runs fetch from that same one.

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo RAG_BUILD_FROM_SOURCE=1 bash
```

## 4. Sign-in

**Bundled Keycloak.** It is served at `https://<host>/idp`, and its admin console is at `/idp/admin/`. The credentials are in `credentials.txt`. The first Admin signs in with a temporary password and must change it. To add people, open realm **rag** and put each person in a group:

| Group | Gets |
|---|---|
| `rag-admins` | Admin (admin console, Knowledge Bases, Applications) |
| `rag-users` | End user (chat) |
| `rag-auditors` | Audit log access |

Keycloak can itself federate to LDAP or Active Directory: see *User Federation* in its admin console.

**Your own identity provider** (Entra ID, Okta, Google Workspace, an existing Keycloak, and so on):

1. Register a public single-page application client with PKCE.
2. Set the redirect URI to `https://<host>/auth/callback` and the post-logout URI to `https://<host>/`.
3. Make sure the access token carries an audience the platform checks, plus a roles or groups claim that contains your Admin and End-user values.

The installer reads the provider's discovery document to find its signing keys.

## 5. Day-2 operations

All operations go through `ragctl`. It is installed at `/usr/local/bin/ragctl`; run it with `sudo`.

| Command | What it does |
|---|---|
| `ragctl status` | Shows containers, health, model endpoints and the last backup. Exits 1 if a service is unhealthy, health is not `ok` or a model endpoint fails, so monitoring can run it. |
| `ragctl logs [api]` | Follows logs |
| `ragctl backup` | Takes an encrypted backup now. A daily backup also runs at 02:30, and the last 7 are kept in `/var/backups/enterprise-rag`. |
| `ragctl restore <file>` | Restores a backup. This is also how you roll back. |
| `ragctl upgrade [--to vX.Y.Z]` | Backs up, then moves to the latest (or given) release |
| `ragctl models show` / `ragctl models check` | Shows or tests the Inference endpoints. `check` prints each model, its endpoint, how long it took to answer and the embedding dimension. |
| `ragctl models set-chat` | Switches the chat model or provider. No re-indexing is needed. |
| `ragctl models set-embeddings [--reindex]` | Switches the embedding model and detects its dimension. Run `ragctl models reindex` afterwards, or pass `--reindex` to do both at once. |
| `ragctl models reindex` | Re-embeds every Document with the configured embedding model. Safe to run again if it is interrupted. |
| `ragctl enable` / `ragctl disable` `telemetry` or `connector` | Turns optional parts on or off |
| `ragctl config get` / `set` / `edit` | Reads or changes settings in `/opt/enterprise-rag/.env`, then applies them |
| `ragctl stop` / `start` / `restart` | Controls the containers |
| `ragctl uninstall [--purge]` | Removes the containers. `--purge` also deletes all data; backups are kept. |

**Changing the embedding model** changes what every stored vector means, so the platform never mixes old and new vectors. After `set-embeddings`, and until `ragctl models reindex` finishes, health reports `degraded` with `embeddings_index: mismatch`, uploads are refused with 409 and a message naming the fix, and search falls back to keyword matching. While the re-index runs, search keeps answering by keywords from the old index until the new one is swapped in. On a large corpus with a cloud vendor, the re-index also costs money. Changing the chat model is instant.

**Backups** are one encrypted file each, holding the database and Keycloak's database (so users come back too), a snapshot of the search index (nothing is embedded again on restore), the uploaded files, the settings (`.env`) and the version. They are encrypted with the key in `/opt/enterprise-rag/backup.key`. The daily job keeps the newest 7; `ragctl backup --keep N` keeps N.

**Restoring** replaces all data and settings with the backup's, except this host's database password and its `COMPOSE_PROJECT_NAME` and `COMPOSE_FILE`, if set. It first decrypts the backup, so a wrong key stops it with `cannot decrypt` before anything is changed. The previous settings are kept as `.env.before-restore`. Caddy's certificates are not in the backup: a domain install gets a new one automatically, and an IP install gets a new self-signed one, which browsers warn about once more.

To also copy each backup to S3-compatible storage, set these with `ragctl config set`:

- `RAG_BACKUP_S3_BUCKET`
- `RAG_BACKUP_S3_ENDPOINT`
- `RAG_BACKUP_S3_ACCESS_KEY`
- `RAG_BACKUP_S3_SECRET_KEY`

**Moving to a new VM:**

1. Install on the new VM.
2. Copy the backup file and `backup.key` to it.
3. Run `sudo ragctl restore <file>`.

## 6. Sizing and memory

Memory limits per container are set in `/opt/enterprise-rag/.env` and can be changed with `ragctl config set`:

| Service | 4 GB VM | 8 GB+ VM | Variable |
|---|---|---|---|
| API (includes the PDF parser) | 1.5 GB | 3 GB | `RAG_MEM_API` |
| OpenSearch | 1.1 GB (heap 512 MB) | 2 GB (heap 1 GB) | `RAG_MEM_OPENSEARCH`, `RAG_OPENSEARCH_HEAP` |
| Keycloak | 640 MB | 640 MB | `RAG_MEM_KEYCLOAK` |
| PostgreSQL | 384 MB | 384 MB | `RAG_MEM_POSTGRES` |
| Frontend, Caddy, Redis | 192 / 96 / 96 MB | same | `RAG_MEM_FRONTEND`, `RAG_MEM_CADDY`, `RAG_MEM_REDIS` |
| Documents parsed at once | 1 | 2 | `INGESTION__CONCURRENCY` |

Telemetry adds about 500 MB. If the API is restarted for running out of memory (`ragctl status` shows it) while it parses very large PDFs, raise `RAG_MEM_API`.

## 7. Security posture

- Only ports 22, 80 and 443 are open. PostgreSQL, OpenSearch and Redis are not published, and Redis has a password.
- All containers restart automatically. Logs are capped at 3 × 10 MB per container. The application containers run as non-root users.
- Sign-in is required (OIDC); API keys are enforced on `/v1/chat/completions`.
- Secrets are generated at install time and kept in `/opt/enterprise-rag/.env` (mode 600).
- Admins can point an Application at a different chat endpoint only on the hosts in `LLM__ALLOWED_ENDPOINT_HOSTS`. That defaults to the hosts you chose at install.
- Remaining gap: inside the Docker network, OpenSearch runs without its security plugin. Nothing outside the VM can reach it.

## 8. Troubleshooting

| Symptom | Check |
|---|---|
| The installer stops at "a model endpoint check failed" | From the app VM, run `curl -H "Authorization: Bearer <key>" <url>/models`. On the Model host, check the firewall allows the app VM's IP (`sudo ragctl-models allow <ip>`). |
| The browser can't reach the domain, or there is no certificate | DNS must point at the VM, and ports 80 and 443 must be open in any cloud security group. Check `ragctl logs caddy`. |
| Sign-in loops or "invalid token" | Check `ragctl config get AUTH__ISSUER` matches the issuer in the token. With an external identity provider, check the audience and role values. |
| Health shows `degraded` with `embeddings_index: mismatch` | The embedding model changed without a re-index. Run `sudo ragctl models reindex`. |
| Everything is slow on a 4 GB VM | Run `ragctl status`. If swap is heavily used, move to 8 GB. |

## 9. Smoke-testing the stack (maintainers)

Before tagging a release, or after changing anything in `deploy/`, run the production stack smoke test from a checkout. It needs Docker with the compose plugin, `curl`, `python3` and `openssl`, plus about 6 GB of free Docker memory. It does not need a real model. The browser login uses the frontend's Playwright, so install it once: `cd frontend && npm ci && npx playwright install chromium`.

```bash
make smoke-prod                                   # or: deploy/smoke/run.sh
SMOKE_SKIP_BUILD=1 deploy/smoke/run.sh            # reuse the images built by the previous run
SMOKE_ALL_PROFILES=1 deploy/smoke/run.sh          # also start the Connector and Telemetry, and require every service healthy
```

The script builds the API and UI images as `local/enterprise-local-rag-*:smoke`. It then starts `deploy/compose.yml` under a throwaway project name (`rag-smoke-<timestamp>`) as an IP install on `https://127.0.0.1:8443`, with `tls internal` and the bundled Keycloak. Its `.env` is written mostly by `ragctl`'s own install steps (secrets, Keycloak, models and features), so those cannot drift apart. The Inference endpoint is a stub OpenAI-compatible server (`deploy/smoke/inference_stub.py`) that answers chat and embeddings. Through Caddy, the script checks that:

- the stub Inference endpoint passes the same endpoint check the installer runs;
- HTTP redirects to HTTPS;
- the UI answers 200 with its runtime config (same-origin API, OIDC issuer at `/idp`);
- `/health` answers 200 with status `ok` and does not list Ollama;
- `/api` without a token answers 401;
- OIDC discovery shows the public issuer;
- after a Keycloak restart, the realm import is skipped and the first Admin still exists, unchanged;
- in a browser (`deploy/smoke/login.spec.ts`), the first Admin signs in through Keycloak, is made to replace the temporary password without being stopped at a profile form, and reaches the Admin surface; an End user, created by the script in `rag-users`, lands on chat, sees nothing of the Admin surface and gets 403 from an Admin API; and every API call the UI makes after sign-in succeeds, with no 401 or CORS error. The browser ignores the internal certificate;
- backup and restore, driven by this checkout's `ragctl` (`RAG_HOME` is the test's directory; its `.env` names the project and the compose overlay through `COMPOSE_PROJECT_NAME` and `COMPOSE_FILE`):
  - a Knowledge Base, an ingested Document and an Application seeded through the API answer a search;
  - `ragctl` writes the daily cron job, and the command it runs, `ragctl backup --keep 7`, leaves 7 backups when 8 older ones (with simulated dates) were there;
  - the backup is one encrypted file holding both databases, the search snapshot, uploads, `.env` and `VERSION`;
  - restoring with the wrong key fails clearly and changes nothing;
  - `ragctl restore` in place, after the Document was deleted and with OpenSearch set to refuse wildcard deletes (`action.destructive_requires_name`), brings back the same Knowledge Base, Document and chunks, Application, search results, uploaded file and Keycloak users;
  - so does `ragctl restore` after every container and volume has been removed;
- an embedding model swap, also through this checkout's `ragctl` (the stub serves `stub-embed` at 384 dimensions and `stub-embed-large` at 768):
  - `ragctl models set-embeddings` switches to `stub-embed-large`, detects 768 dimensions and warns that a re-index is required;
  - `/health` then reports `degraded` with an `embeddings_index` mismatch, an upload gets 409 naming `ragctl models reindex`, and search still finds the seeded Document by keywords;
  - `ragctl models check` reports the model, endpoint, latency and dimension of both endpoints;
  - after `ragctl models reindex`, `/health` is `ok`, hybrid search finds the seeded Document again, nothing was lost, and a new upload is ingested.

HTTPS is checked against Caddy's own root certificate rather than with certificate checks turned off, so the certificate must be valid for the IP address. Each check prints `PASS` or `FAIL`. The script exits 1 if any check fails, and then prints the service logs (and, for the browser login, Playwright's output and the page it last saw). Whatever the outcome, it removes its containers, volumes and temporary directory. It leaves the images in place for `SMOKE_SKIP_BUILD=1`.

| Variable | Default | Meaning |
|---|---|---|
| `SMOKE_HTTP_PORT` / `SMOKE_HTTPS_PORT` | `8080` / `8443` | Host ports for Caddy, so the test runs beside other stacks |
| `SMOKE_TIMEOUT` | `900` | Seconds to wait for every service to become healthy |
| `SMOKE_KEEP` | `0` | `1` leaves the stack running and prints the command that removes it |

`deploy/smoke/` is not part of the release bundle.

### Unattended install test (release checklist)

The smoke test starts the stack directly. It does not run the installer on a bare machine, and CI cannot host one, because the test needs a privileged, systemd-booted container and builds the images inside it. So, before tagging a release (and after changing `install.sh` or `ragctl install`), run the install test from a checkout and record the result in the release notes:

```bash
make smoke-install                                # or: deploy/smoke/install-test.sh
```

It needs Docker that can run privileged containers (Docker Desktop, or a Linux host with cgroup v2), about 5 GB of free Docker memory, internet access, and 20 to 40 minutes. It tests the **committed** `HEAD`: the installer clones it from a git bundle, so commit first.

The script boots a bare Ubuntu 24.04 container that has only systemd in it, with the stub Inference endpoint beside it. It runs this checkout's `install.sh` inside, unattended with `RAG_BUILD_FROM_SOURCE=1`, as an IP install with the bundled Keycloak, and checks that:

1. with one vCPU (CPU affinity), the install is refused with "needs at least 2 vCPU (found 1)" before anything is configured;
2. with an unreachable embedding endpoint, the install stops with a clear message, and the next run carries on without `--force`, keeping the secrets it generated;
3. the install finishes with no prompts, and afterwards:
   - Docker and the Compose plugin are installed, Docker logs are capped, and unattended security upgrades are on;
   - `ragctl status` passes: every service is healthy, health is `ok`, and both model endpoints answer;
   - ufw is active, denies incoming traffic by default, and allows only 22, 80 and 443;
   - `/opt/enterprise-rag/.env` is owned by root with mode 600;
   - the Docling models are cached;
   - the platform answers through Caddy;
4. running it again without `--force` is refused with a message that names `--force`. With `--force`, it keeps every secret, the backup key and a database row written beforehand, and `ragctl status` passes again.

`INSTALL_TEST_KEEP=1` leaves the machine running (`docker exec -it <name> bash`). `INSTALL_TEST_MEMORY` (default `5g`) caps its memory.

If you have a real Ubuntu 24.04 VM, the same steps apply there by hand: run the unattended install from section 3 with `RAG_BUILD_FROM_SOURCE=1`, check that `sudo ragctl status` passes, `sudo ufw status` lists only 22, 80 and 443, and `stat -c '%U %a' /opt/enterprise-rag/.env` prints `root 600`. Then re-run it with `-s -- --force` and check `ragctl status` again.

### Model host install test (release checklist)

Before tagging a release, and after changing `install.sh --model-host`, `ragctl-models` or the Model host compose files, run the Model host install test from a checkout and record the result in the release notes. Like the install test, it tests the **committed** `HEAD`.

```bash
make smoke-model-host                             # or: deploy/smoke/model-host-test.sh
MODELHOST_TEST_APP=0 deploy/smoke/model-host-test.sh   # the Model host only, about 10 minutes
```

It boots two bare Ubuntu 24.04 containers on one private network: a Model host without a GPU, and an app VM. A third container on the same network stands in for any other machine. The test runs `install.sh --model-host` unattended on the Model host, with a small chat model (`qwen2.5:0.5b`) and a small embedding model (`all-minilm`), and checks that:

1. the install finishes on the CPU with a warning, takes no NVIDIA step and asks nothing, without `RAG_YES`, and pulls both models;
2. the gateway answers 401 without the key or with a wrong one, and 404 outside `/v1` even with the key (Ollama's own API included), and with the key it proxies chat and embeddings;
3. ufw allows the gateway port (11435) only from the app VM: the other container cannot connect, and Ollama's own port (11434) is reachable from neither;
4. `ragctl-models key` shows the key, `ragctl-models pull` and `rm` add and remove a model in `ragctl-models list`, and re-running the install keeps the key;
5. the app VM installs unattended with **My own Model host** (`RAG_CHAT_SOURCE=modelhost`), using the endpoint and key the Model host printed; then `ragctl models check` passes against the Model host, and an Application answers a question about an ingested Document end to end, through Caddy (`deploy/smoke/ask_e2e.py`).

It needs about 7 GB of free Docker memory with the app VM, internet access to pull the models, and 30 to 50 minutes. `MODELHOST_TEST_MEMORY` (default `3g`) and `INSTALL_TEST_MEMORY` (default `5g`) cap the two machines, and `INSTALL_TEST_KEEP=1` leaves them running.
