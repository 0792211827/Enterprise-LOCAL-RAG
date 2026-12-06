# Models are pluggable Inference endpoints and never run on the app host

Status: accepted.

The production app host runs no model server. It runs the API, UI, Postgres, OpenSearch, Redis, the identity provider and a reverse proxy, which fits a 4 GB VM. Every chat, embedding, reranking and vision model is reached as an **Inference endpoint**: a self-hosted Model host (a separate GPU VM, set up with `ragctl-models`), an existing OpenAI-compatible server, or an outside vendor. The single plug is the OpenAI-compatible protocol (plus native Ollama), with per-vendor presets rather than per-vendor SDKs. The platform stays local-first: an Operator may connect an outside vendor, but does so knowingly, and the text sent to it leaves the company network.

The alternatives were running Ollama beside the app (what existed: it needs the largest VM, and model choice is tied to the app host's hardware), loading embeddings in-process (about 2.3 GB resident in the API, duplicated per worker), native SDKs per vendor (more code to maintain for each provider), and a LiteLLM gateway (wider vendor coverage, but 300–500 MB of RAM on every install). Only self-hosted endpoints are verified; vendor presets are expected to work through their OpenAI-compatible APIs.

Chat models are chosen per Application by Admins. Embedding, reranking and vision endpoints are Operator settings, because changing the embedding model invalidates every stored vector: the platform refuses vector search while the configured model or dimension differs from the index, and an Operator-run re-index re-embeds every Document. Docling's layout model is the one model still run on the app host, CPU-only, as part of parsing.
