"""Conversation summaries: the oldest turns of a long Conversation, replaced by text the Application's model writes.

When an answer's prompt had to leave earlier messages out, a summary of everything up to the first message it kept
is written after the answer has been sent, from the previous summary (if any) and the messages that fell out since.
The next question is given it in place of those messages. Writing it never delays or fails an answer: until it is
stored, or when the call fails or times out, the next turn simply trims instead. The text is stored privately on the
Conversation and nowhere else: not logged, audited or sent to Telemetry.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session
from src.repositories import ConversationRepository
from src.services.chat.attachments import estimate_tokens
from src.services.chat.follow_up import ask_model, transcript
from src.services.telemetry import current_telemetry

logger = logging.getLogger(__name__)

# A summary is held to a third of the history share, so the turns after it still fit beside it; never under this.
MIN_SUMMARY_TOKENS = 64
# What the summary call itself may read, besides its instructions and its answer.
PROMPT_OVERHEAD_TOKENS = 200

SUMMARY_PROMPT = """Summarise the earlier part of a conversation between a user and an assistant, so that the assistant \
can carry on the conversation without the full text. Keep facts, names, numbers, decisions and open questions; leave out \
greetings and pleasantries. Write at most {words} words. Reply with the summary only.
{previous}
Conversation:
{turns}

Summary:"""


@dataclass(frozen=True)
class SummaryJob:
    """Everything needed to write a summary once the request is over: plain values, no request-scoped session."""

    conversation_id: Any
    owner_subject: str
    covers: int  # how many leading messages the new summary stands in for
    previous: Optional[str]  # the summary it rolls forward
    messages: List[Dict[str, str]]  # the messages that fell out since ``previous``
    llm: Any
    model: str
    context_window: Optional[int]
    max_tokens: int  # how long the summary may be
    input_tokens: int  # how much of the conversation the call may read
    timeout: float


def summary_job(
    conversation_id: Any,
    owner_subject: str,
    messages: Sequence[Any],
    covered: int,
    previous: Optional[str],
    first_given: int,
    *,
    llm: Any,
    model: str,
    context_window: Optional[int],
    budget_tokens: int,
    history_tokens: int,
    timeout: float,
) -> Optional[SummaryJob]:
    """The summary to write after an answer whose prompt began at message ``first_given``, or None if every message
    from the end of the current summary (``covered``) on was given."""
    if first_given <= covered:
        return None
    max_tokens = max(MIN_SUMMARY_TOKENS, history_tokens // 3)
    return SummaryJob(
        conversation_id=conversation_id,
        owner_subject=owner_subject,
        covers=first_given,
        previous=previous,
        messages=[{"role": m.role, "content": m.content} for m in messages[covered:first_given]],
        llm=llm,
        model=model,
        context_window=context_window,
        max_tokens=max_tokens,
        input_tokens=max(budget_tokens - max_tokens - PROMPT_OVERHEAD_TOKENS, MIN_SUMMARY_TOKENS),
        timeout=timeout,
    )


async def write_summary(job: SummaryJob, open_session: Callable[[], ContextManager[Session]]) -> None:
    """Write and store the summary. Never raises: a failure is counted and logged by type, and the next turn trims."""
    telemetry = current_telemetry()
    try:
        text = await asyncio.wait_for(ask_model(job.llm, job.model, _prompt(job), job.context_window), job.timeout)
        text = text[: job.max_tokens * 4]
        with open_session() as session:
            repo = ConversationRepository(session)
            conversation = repo.get_owned(job.conversation_id, job.owner_subject)
            if conversation is None:  # deleted meanwhile: nothing outlives it
                return
            repo.save_summary(conversation, text, job.covers)
    except Exception as exc:  # noqa: BLE001 - the answer is already delivered; the next turn trims instead
        # The type only: a provider's error text can echo the Conversation.
        logger.warning("Writing a Conversation summary failed: %s", type(exc).__name__)
        telemetry.record_summary(False)
        return
    telemetry.record_summary(True)


def _prompt(job: SummaryJob) -> str:
    previous = f"\nSummary so far:\n{job.previous}\n" if job.previous else ""
    room = job.input_tokens - estimate_tokens(previous)
    # The newest messages that fit what the call may read; one too long on its own is cut.
    kept: List[Dict[str, str]] = []
    for message in reversed(job.messages):
        size = estimate_tokens(message["content"]) + 4
        if size > room:
            if not kept:
                kept.append({**message, "content": message["content"][: max(room, 0) * 4]})
            break
        kept.append(message)
        room -= size
    return SUMMARY_PROMPT.format(words=job.max_tokens * 3 // 4, previous=previous, turns=transcript(list(reversed(kept))))
