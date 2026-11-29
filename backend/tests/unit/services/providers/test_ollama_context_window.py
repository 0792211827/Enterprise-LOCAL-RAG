"""Ollama takes the context size per request (``options.num_ctx``), so the Context window is sent to it."""

import json

import httpx
import pytest
from src.config import Settings
from src.services.ollama.client import OllamaClient

CHUNKS = [{"chunk_text": "Refunds take 14 days.", "title": "Policy"}]


@pytest.fixture
def ollama(monkeypatch):
    seen: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=b'{"response": "ok", "done": true}\n')

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    return OllamaClient(Settings()), seen


async def test_the_context_window_is_sent_as_num_ctx(ollama):
    client, seen = ollama
    await client.generate_rag_answer("q", CHUNKS, model="m", context_window=65536)
    async for _ in client.generate_rag_answer_stream("q", CHUNKS, model="m", context_window=65536):
        pass

    assert [body["options"]["num_ctx"] for body in seen] == [65536, 65536]


async def test_without_a_context_window_ollama_uses_its_own_default(ollama):
    client, seen = ollama
    async for _ in client.generate_rag_answer_stream("q", CHUNKS, model="m"):
        pass

    assert "options" not in seen[0]
