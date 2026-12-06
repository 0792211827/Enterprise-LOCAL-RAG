"""A stand-in OpenAI-compatible Inference endpoint for the production smoke test. Standard library only.

    GET  /v1/models             the chat model and every embedding model
    POST /v1/chat/completions   always answers "pong" (plain or streamed)
    POST /v1/embeddings         deterministic unit vectors, as long as the requested model's dimension

STUB_EMBED_MODELS lists the embedding models as name:dimension pairs (default stub-embed:384), so the smoke test
can switch to a model of another dimension; an unknown model gets 404, as from a real server.

No model runs: the smoke test checks the platform's wiring, not answer quality.
"""

import hashlib
import json
import math
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHAT_MODEL = os.environ.get("STUB_CHAT_MODEL", "stub-chat")
EMBED_MODELS = {
    name.strip(): int(dimension)
    for name, _, dimension in (pair.partition(":") for pair in os.environ.get("STUB_EMBED_MODELS", "stub-embed:384").split(","))
    if name.strip()
}
ANSWER = "pong"


def embed(text: str, dimension: int) -> list:
    seed = hashlib.sha256(text.encode()).digest()
    raw = [((seed[i % len(seed)] + i) % 251) / 251.0 - 0.5 for i in range(dimension)]
    norm = math.sqrt(sum(x * x for x in raw)) or 1.0
    return [x / norm for x in raw]


class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            models = [{"id": m, "object": "model", "owned_by": "stub"} for m in (CHAT_MODEL, *EMBED_MODELS)]
            return self._json(200, {"object": "list", "data": models})
        if self.path == "/healthz":
            return self._json(200, {"status": "ok"})
        self._json(404, {"error": {"message": f"no route {self.path}"}})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.rstrip("/").removeprefix("/v1")
        body = self._body()
        if path == "/embeddings":
            model = body.get("model") or next(iter(EMBED_MODELS))
            if model not in EMBED_MODELS:
                return self._json(404, {"error": {"message": f"model '{model}' not found", "type": "invalid_request_error"}})
            inputs = body.get("input") or []
            inputs = [inputs] if isinstance(inputs, str) else inputs
            vectors = [embed(str(t), EMBED_MODELS[model]) for t in inputs]
            data = [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]
            usage = {"prompt_tokens": len(inputs), "total_tokens": len(inputs)}
            return self._json(200, {"object": "list", "model": model, "data": data, "usage": usage})
        if path == "/chat/completions":
            model = body.get("model", CHAT_MODEL)
            created = int(time.time())
            if body.get("stream"):
                return self._stream(model, created)
            choice = {"index": 0, "message": {"role": "assistant", "content": ANSWER}, "finish_reason": "stop"}
            usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
            return self._json(
                200,
                {
                    "id": "stub",
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [choice],
                    "usage": usage,
                },
            )
        self._json(404, {"error": {"message": f"no route {self.path}"}})

    def _stream(self, model: str, created: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "content": ANSWER}, None), ({}, "stop")):
            chunk = {
                "id": "stub",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("STUB_PORT", "8080"))
    embed_models = ", ".join(f"{name} x {dimension}" for name, dimension in EMBED_MODELS.items())
    print(f"inference stub on :{port} ({CHAT_MODEL}; {embed_models})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
