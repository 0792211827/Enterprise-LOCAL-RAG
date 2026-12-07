# Hardening the development stack

For a production server, use the packaged deployment in `deploy/`. It is
installed with one command and managed with `ragctl`, and covers HTTPS, sign-in,
backups, upgrades and memory limits for a 4 GB VM. See
[docs/deployment/production.md](production.md) and
[docs/deployment/model-host.md](model-host.md). This page is for running the development `compose.yml` stack behind your own
proxy.

`compose.yml` publishes every service on every host interface, which is
convenient on a laptop and wrong anywhere else. The opt-in
`compose.hardened.yml` overlay removes that:

```bash
make start-hardened   # docker compose -f compose.yml -f compose.hardened.yml up --build -d
make health-hardened
```

| Service | Default stack | Hardened |
|---------|---------------|----------|
| API, admin UI | `0.0.0.0` | `127.0.0.1` only. Put your reverse proxy or ingress in front. |
| PostgreSQL, Redis, OpenSearch (+ Dashboards), Ollama | `0.0.0.0` | Not published. Reachable only by the other containers on `rag-network`. |
| Telemetry profile: Collector, Prometheus, Tempo | `127.0.0.1` | Not published. |
| Telemetry profile: Grafana | `127.0.0.1` | `RAG_BIND_ADDRESS` (loopback by default), still with a required admin password and no anonymous access. |

The containers talk to each other exactly as before (`postgres:5432`,
`opensearch:9200`, …), so nothing else changes. Optional variables:
`RAG_BIND_ADDRESS` publishes on a specific internal interface instead of
loopback, and `RAG_API_PORT` and `RAG_FRONTEND_PORT`
change the host ports. The admin UI calls the API from the browser at
`RAG_PUBLIC_API_URL`, read by the frontend container at start-up. Set it to the
URL your proxy serves the API on, or leave it empty when the proxy serves the UI
and API on one origin. It stacks with other overlays; put it last:
`docker compose -f compose.yml -f compose.override.yml -f compose.hardened.yml up -d`.

Plain `make health` reports OpenSearch and Ollama as "not responding" on a
hardened stack. That's the point: their ports are closed. `make
health-hardened` checks them from inside the network instead.

**The overlay is network isolation, and only that.** Before going live:

- Turn on identity: `AUTH__MODE=jwt` or `trusted_header` (see
  [Authentication](../authentication.md)). For the admin UI, also set
  `RAG_PUBLIC_AUTH_MODE`. If you use `trusted_header`, make sure the API is
  reachable only through the proxy that sets the headers.
- Turn on the audit log: `AUDIT__LEVEL=metadata` or `full`.
- Change the default credentials. PostgreSQL's `rag_password` is in
  `compose.yml` and `POSTGRES_DATABASE_URL`.
- Know what is still unauthenticated *inside* `rag-network`: OpenSearch runs
  with its security plugin disabled, and Redis has no password by default.
  Anything that can join the network can read the index and the answer cache.
  Enabling OpenSearch TLS and credentials is a planned follow-up.

Roll back by starting without the overlay (`make start`).
