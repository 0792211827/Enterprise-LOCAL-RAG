# Model host

A **Model host** is a separate GPU VM that serves the chat model and the embedding model to one or more app VMs ([ADR 0007](../adr/0007-models-are-pluggable-endpoints-never-on-the-app-host.md)). The app VM treats it like any other OpenAI-compatible Inference endpoint, so you can replace it with vLLM, a cloud vendor or anything else later.

## Install

On an Ubuntu 22.04 or 24.04 VM with an NVIDIA GPU (without one, models run on the CPU: fine for testing, too slow for real use):

```bash
curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash -s -- --model-host
```

`ragctl-models install`:

1. Installs Docker. It installs the NVIDIA driver if it is missing, then asks you to **reboot and run `sudo ragctl-models install` again**.
2. Installs the NVIDIA Container Toolkit.
3. Starts Ollama, bound to localhost only, behind a small gateway that accepts only the OpenAI-compatible `/v1` API with a bearer key.
4. Opens the gateway port (11435) **only to the app VM IPs you give it**. Alternatively, give it a domain name to get HTTPS on 443; use that when traffic crosses the internet.
5. Downloads the chat model you choose and an embedding model (default `bge-m3`, 1024 dimensions, multilingual), then tests both through the gateway.
6. Prints the endpoint, API key and model names to enter on the app VM.

Unattended:

```bash
... | sudo RAG_NONINTERACTIVE=1 RAG_APP_IPS=10.0.0.4 RAG_MODELHOST_CHAT_MODEL=qwen2.5:7b bash -s -- --model-host
```

Without a GPU, an unattended install continues on the CPU after a warning (`RAG_MODELHOST_CPU=1` skips the GPU setup altogether). Running the installer again updates the files and keeps the API key, so the app VMs stay connected.

Then, on the app VM, choose **My own Model host** and enter the printed endpoint, key and models, or unattended:

```bash
... | sudo RAG_NONINTERACTIVE=1 RAG_CHAT_SOURCE=modelhost RAG_CHAT_URL=http://10.0.0.5:11435/v1 RAG_CHAT_API_KEY=<key> \
  RAG_CHAT_MODEL=qwen2.5:7b RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=bge-m3 ... bash
sudo ragctl models check
```

## Choosing models

Any model from <https://ollama.com/library> works. The installer suggests a chat model that fits the GPU memory:

| GPU memory | Suggested chat model |
|---|---|
| < 10 GB | `qwen2.5:3b` |
| 10–20 GB | `qwen2.5:7b` |
| 20–40 GB | `qwen2.5:14b` |
| ≥ 40 GB | `qwen2.5:32b` |

The embedding model also needs about 1–2 GB of GPU memory. Both models stay loaded together.

To switch models, first download the new one on the Model host:

```bash
sudo ragctl-models pull llama3.1:8b
```

Then select it on the app VM:

```bash
sudo ragctl models set-chat        # instant
sudo ragctl models set-embeddings  # re-embeds every Document
```

## Commands

| Command | |
|---|---|
| `ragctl-models status` | Containers, GPU memory and utilisation, loaded models, endpoint |
| `ragctl-models pull <model>` / `ragctl-models rm <model>` / `ragctl-models list` | Manage models |
| `ragctl-models allow <ip>` | Let another app VM connect |
| `ragctl-models key [--rotate]` | Show or replace the API key. After rotating, run `ragctl models set-chat` and `set-embeddings` on each app VM. |
| `ragctl-models test` | Chat and embeddings round trip through the gateway |
| `ragctl-models logs` | Follow logs |
| `ragctl-models uninstall [--purge]` | Remove the containers. `--purge` also deletes the models. |

## Using vLLM, TEI or another server instead

Anything that speaks the OpenAI API works. On the app VM, choose **"Another OpenAI-compatible endpoint"** and enter its base URL including `/v1`. For high concurrency, vLLM (chat) and Hugging Face TEI (embeddings) are good choices; see [inference-backends.md](inference-backends.md). Protect the endpoint the same way `ragctl-models` does: a firewall that allows only the app VMs, plus an API key or a private network.
