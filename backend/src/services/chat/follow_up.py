"""Rewriting a follow-up as a standalone search question, and the small model calls Conversations make besides answering.

"And does it carry over?" searches badly on its own. With history, the Application's own model rewrites it as a
question that stands alone ("Do unused annual leave days carry over?"), which is what the Knowledge Bases are searched
with. The call has a hard timeout and never fails the answer: if it fails or is slow, the search falls back to "the
previous question + this question". The rewritten text is used for searching only; it is not stored, logged, audited
or sent to Telemetry.
"""

import asyncio
import logging
from typing import Any, Dict, Optional, Sequence

from src.services.chat.history import retrieval_query
from src.services.telemetry import current_telemetry

logger = logging.getLogger(__name__)

# The newest turns the rewrite is shown, each cut to a length: enough to resolve "it" and "that", and cheap.
REWRITE_TURNS = 6
REWRITE_TURN_CHARACTERS = 1000
MAX_REWRITE_CHARACTERS = 1000

REWRITE_PROMPT = """Rewrite the user's last question as one standalone search question that can be understood without \
the conversation. Keep the names, numbers and terms from the conversation that the question refers to. Do not answer it. \
Reply with the rewritten question only.

Conversation:
{turns}

Last question: {question}

Standalone question:"""


async def ask_model(llm: Any, model: str, prompt: str, context_window: Optional[int] = None) -> str:
    """The text the model returns for ``prompt``; raises when the call fails or returns nothing usable."""
    # Ollama reads sampling and its context size per request from ``options``; OpenAI-compatible providers read
    # ``temperature`` and ignore ``options``.
    options: Dict[str, Any] = {"temperature": 0.0, **({"num_ctx": context_window} if context_window else {})}
    response = await llm.generate(model=model, prompt=prompt, temperature=0.0, options=options)
    text = response.get("response") if isinstance(response, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError("the model returned no text")
    return text.strip()


def transcript(turns: Sequence[Dict[str, str]], characters: Optional[int] = None) -> str:
    return "\n".join(
        f"{'User' if turn['role'] == 'user' else 'Assistant'}: {(turn.get('content') or '')[:characters]}" for turn in turns
    )


async def search_text(
    llm: Any,
    model: str,
    question: str,
    history: Sequence[Dict[str, str]],
    *,
    rewrite: bool,
    timeout: float,
    context_window: Optional[int] = None,
) -> Optional[str]:
    """What to search the Knowledge Bases with for ``question``; ``None`` means as asked (nothing earlier to follow).

    With ``rewrite`` on, the model rewrites it as a standalone question; otherwise, or when that call fails or takes
    longer than ``timeout`` seconds, the previous question and this one are searched together.
    """
    fallback = retrieval_query(question, history)
    if fallback is None or not rewrite:
        return fallback
    prompt = REWRITE_PROMPT.format(turns=transcript(list(history)[-REWRITE_TURNS:], REWRITE_TURN_CHARACTERS), question=question)
    rewritten: Optional[str] = None
    try:
        answer = await asyncio.wait_for(ask_model(llm, model, prompt, context_window), timeout)
        rewritten = _one_question(answer)
    except Exception as exc:  # noqa: BLE001 - a failed rewrite only costs search quality
        # The type only: a provider's error text can echo the prompt.
        logger.warning("Follow-up rewrite failed, searching with the previous question instead: %s", type(exc).__name__)
    current_telemetry().record_rewrite(rewritten is not None)
    return rewritten or fallback


def _one_question(answer: str) -> Optional[str]:
    """The rewritten question from the model's reply: its first line, without a label or quotes."""
    line = next((line.strip() for line in answer.splitlines() if line.strip()), "")
    if line.lower().startswith("standalone question:"):
        line = line[len("standalone question:") :].strip()
    line = line.strip("\"'` ")
    return line if 0 < len(line) <= MAX_REWRITE_CHARACTERS else None
