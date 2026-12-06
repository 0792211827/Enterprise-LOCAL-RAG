from types import SimpleNamespace

from src.cli.check_endpoints import run_checks


class FakeEmbeddings:
    model_name = "fake-embed"

    def __init__(self, dimension):
        self._dimension = dimension
        self.closed = False

    async def embed_passages(self, texts, batch_size=100):
        return [[0.0] * self._dimension for _ in texts]

    async def close(self):
        self.closed = True


class FakeLLM:
    def __init__(self, reply="pong", error=None):
        self.reply, self.error = reply, error

    async def generate(self, model, prompt, stream=False, **kwargs):
        if self.error:
            raise self.error
        return {"response": self.reply}


def settings(dimension=1024):
    return SimpleNamespace(llm=SimpleNamespace(model="chat-model"), embedding=SimpleNamespace(dimension=dimension))


async def test_passes_when_chat_answers_and_dimension_matches():
    embeddings = FakeEmbeddings(1024)
    results = await run_checks(settings(1024), llm=FakeLLM(), embeddings=embeddings)
    assert [ok for ok, _, _ in results] == [True, True]
    assert embeddings.closed


async def test_fails_on_embedding_dimension_mismatch():
    results = await run_checks(settings(1024), llm=FakeLLM(), embeddings=FakeEmbeddings(768))
    ok, name, detail = results[1]
    assert (ok, name) == (False, "embeddings")
    assert "768" in detail and "1024" in detail


async def test_fails_when_chat_endpoint_errors_or_answers_empty():
    errored = await run_checks(settings(), llm=FakeLLM(error=ConnectionError("refused")), embeddings=FakeEmbeddings(1024))
    empty = await run_checks(settings(), llm=FakeLLM(reply="  "), embeddings=FakeEmbeddings(1024))
    assert errored[0][0] is False and "refused" in errored[0][2]
    assert empty[0][0] is False
