"""Check the configured chat and embedding Inference endpoints before the platform relies on them.

Run by the installer (``ragctl install``) and ``ragctl status`` against the settings in ``.env``:

    python -m src.cli.check_endpoints            # chat + embeddings
    python -m src.cli.check_endpoints --skip-chat

Each line names the model, its endpoint and how long the call took.
Chat: the endpoint answers a plain completion with the configured model (Ollama native or OpenAI-compatible).
Embeddings: one passage is embedded and the vector length must equal EMBEDDING__DIMENSION; a different length
would silently corrupt the index. Exit status is 0 when every check passes, 1 otherwise.
"""

import argparse
import asyncio
import sys
import time
from typing import Any, List, Optional, Tuple

Result = Tuple[bool, str, str]  # (ok, name, detail)


def _elapsed_ms(started: float) -> str:
    return f"{round((time.perf_counter() - started) * 1000)} ms"


async def check_chat(llm: Any, model: str, endpoint: str) -> Result:
    where = f"{model} at {endpoint}"
    started = time.perf_counter()
    try:
        reply = await llm.generate(model, "Reply with the single word: pong", temperature=0)
        text = (reply.get("response") or "").strip()
        if not text:
            return False, "chat", f"{where} returned an empty answer ({_elapsed_ms(started)})"
        return True, "chat", f"{where} answered {text[:40]!r} in {_elapsed_ms(started)}"
    except Exception as exc:  # noqa: BLE001 - a failing probe is a result, not a crash
        return False, "chat", f"{where}: {type(exc).__name__}: {exc} ({_elapsed_ms(started)})"


async def check_embeddings(embeddings: Any, expected_dimension: int, model: str, endpoint: str) -> Result:
    where = f"{model} at {endpoint}"
    started = time.perf_counter()
    try:
        vectors = await embeddings.embed_passages(["The platform checks its embedding endpoint."])
    except Exception as exc:  # noqa: BLE001
        return False, "embeddings", f"{where}: {type(exc).__name__}: {exc} ({_elapsed_ms(started)})"
    latency = _elapsed_ms(started)
    got = len(vectors[0]) if vectors and vectors[0] else 0
    if got != expected_dimension:
        return (
            False,
            "embeddings",
            f"{where} returned {got}-dimensional vectors in {latency}; EMBEDDING__DIMENSION is {expected_dimension}",
        )
    return True, "embeddings", f"{where}, {got} dimensions, {latency}"


async def run_checks(settings: Any, llm: Any = None, embeddings: Any = None, skip_chat: bool = False) -> List[Result]:
    results: List[Result] = []
    if not skip_chat:
        if llm is None:
            from src.services.providers.llm.factory import make_llm_provider

            llm = make_llm_provider(settings)
        results.append(await check_chat(llm, settings.llm.model, settings.llm.endpoint))
    if embeddings is None:
        from src.services.providers.embeddings.factory import make_embedding_provider

        embeddings = make_embedding_provider(settings)
    embedding = settings.embedding
    try:
        results.append(await check_embeddings(embeddings, embedding.dimension, embedding.model, embedding.endpoint))
    finally:
        await embeddings.close()
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--skip-chat", action="store_true", help="Only check the embedding endpoint")
    args = parser.parse_args(argv)

    from src.config import get_settings

    results = asyncio.run(run_checks(get_settings(), skip_chat=args.skip_chat))
    for ok, name, detail in results:
        print(f"{'PASS' if ok else 'FAIL':<4}  {name}: {detail}")
    return 0 if all(ok for ok, _, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
