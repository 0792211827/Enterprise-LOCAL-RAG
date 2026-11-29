"""Context management: how much an Application's model can read, and how each prompt is assembled to fit.

A model configuration records its Context window; an Application's Context settings decide how much of it one
request may use (the Context budget) and how that is shared. The system prompt and the question come off the top and
are never cut; the rest is divided between retrieved passages, earlier turns and Attachments. Token counts are
estimates, about four characters a token, so the budget keeps a safety margin.
"""

import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence

from src.config import Settings
from src.services.chat.attachments import estimate_tokens
from src.services.ollama.prompts import RAGPromptBuilder

# Where an Application keeps its Context settings, inside its JSON ``extra_metadata``.
CONTEXT_KEY = "context"
CONTEXT_FIELDS = (
    "usable_fraction",
    "passages_share",
    "history_share",
    "attachments_share",
    "min_passages",
    "history_mode",
    "follow_up_rewrite",
)
HISTORY_MODES = ("window", "summary")
CATEGORIES = ("passages", "history", "attachments")

# Words per chunk to tokens: about four characters a token, a little over a token a word.
TOKENS_PER_WORD = 4 / 3

TOO_LONG_MESSAGE = "Your question is too long for this assistant. Shorten it and try again."


class ContextSettingsError(ValueError):
    """A Context setting is outside the operator's limits. The message names the limit."""


class ContextOverflow(ValueError):
    """The system prompt and question alone exceed the Context budget, so nothing can be sent."""


def check_context_window(window: Optional[int], settings: Settings) -> None:
    """Raise unless ``window`` is unset or within 1 and the operator's cap."""
    if window is None:
        return
    cap = settings.context.max_window
    if not 1 <= window <= cap:
        raise ContextSettingsError(f"The Context window must be between 1 and {cap} tokens (CONTEXT__MAX_WINDOW).")


def context_window(application: Any, settings: Settings) -> int:
    """The Context window the Application's model is used with: its model configuration's, else the operator's default."""
    config = getattr(application, "model_configuration", None)
    return getattr(config, "context_window", None) or settings.context.default_window


def stored_context(application: Any) -> Dict[str, Any]:
    """The Context settings the Application set itself (none for one created before them)."""
    return dict((getattr(application, "extra_metadata", None) or {}).get(CONTEXT_KEY) or {})


def application_context(stored: Dict[str, Any], settings: Settings) -> Dict[str, Any]:
    """Context settings with the operator's defaults filled in for any not set."""
    defaults = settings.context
    resolved = {
        "usable_fraction": defaults.default_usable_fraction,
        "passages_share": defaults.default_passages_share,
        "history_share": defaults.default_history_share,
        "attachments_share": defaults.default_attachments_share,
        "min_passages": defaults.default_min_passages,
        "history_mode": defaults.default_history_mode,
        "follow_up_rewrite": defaults.default_follow_up_rewrite,
    }
    resolved.update({key: value for key, value in stored.items() if key in CONTEXT_FIELDS and value is not None})
    return resolved


def check_application_context(values: Dict[str, Any], settings: Settings) -> None:
    """Raise unless resolved Context settings are within the operator's limits, naming the limit broken."""
    caps = settings.context
    fraction = values["usable_fraction"]
    if not 0 < fraction <= caps.max_usable_fraction:
        raise ContextSettingsError(
            f"The usable fraction must be above 0 and at most {caps.max_usable_fraction} (CONTEXT__MAX_USABLE_FRACTION)."
        )
    shares = [values[f"{category}_share"] for category in CATEGORIES]
    if any(not 0 <= share <= 100 for share in shares) or sum(shares) != 100:
        raise ContextSettingsError("The passage, history and Attachment shares must each be 0-100 and add up to 100.")
    if not 0 <= values["min_passages"] <= caps.max_passages:
        raise ContextSettingsError(
            f"The minimum passage count must be between 0 and {caps.max_passages} (CONTEXT__MAX_PASSAGES)."
        )
    if values["history_mode"] not in HISTORY_MODES:
        raise ContextSettingsError(f"The history mode must be one of: {', '.join(HISTORY_MODES)}.")


@dataclass(frozen=True)
class ContextBudget:
    """How many tokens one request may send, and how they are shared."""

    window: int
    usable_fraction: float
    safety_margin: float
    shares: Dict[str, int]
    min_passages: int
    max_passages: int
    passage_tokens: int  # the expected size of one retrieved passage
    history_mode: str = "window"
    follow_up_rewrite: bool = False

    @property
    def summarises(self) -> bool:
        return self.history_mode == "summary"

    def applied(self) -> Dict[str, Any]:
        """The settings this budget applied, for the Audit log: numbers and names only, never text."""
        return {
            "window": self.window,
            "usable_fraction": self.usable_fraction,
            "split": dict(self.shares),
            "min_passages": self.min_passages,
            "history_mode": self.history_mode,
        }

    def history_allowance(self) -> int:
        """The tokens the history share holds of the whole budget, before any share flows to it."""
        return self.tokens * self.shares.get("history", 0) // 100

    @property
    def tokens(self) -> int:
        return math.floor(self.window * self.usable_fraction * (1 - self.safety_margin))

    def room(self, system_prompt: Optional[str], question: str) -> int:
        """Tokens left for passages, history and Attachments once the system prompt and question are counted.

        :raises ContextOverflow: when those two alone do not fit; they are never cut.
        """
        fixed = system_prompt_tokens(system_prompt) + estimate_tokens(question)
        if fixed > self.tokens:
            raise ContextOverflow(TOO_LONG_MESSAGE)
        return self.tokens - fixed

    def passages_to_retrieve(self, room: int, top_k: int, history: Sequence[int], attachments: Sequence[int]) -> int:
        """How many passages to ask the search for: what the passage share (and any share the others leave unused)
        holds, never fewer than the retrieval profile's top-k or the minimum kept, nor more than the operator's cap."""
        wanted = self.max_passages * self.passage_tokens
        allowance = _allowances(room, {"passages": wanted, "history": sum(history), "attachments": sum(attachments)}, self.shares)
        fits = allowance["passages"] // max(self.passage_tokens, 1)
        return max(top_k, self.min_passages, min(fits, self.max_passages))


def context_budget(application: Any, settings: Settings) -> ContextBudget:
    values = application_context(stored_context(application), settings)
    return ContextBudget(
        window=context_window(application, settings),
        usable_fraction=values["usable_fraction"],
        safety_margin=settings.context.safety_margin,
        shares={category: values[f"{category}_share"] for category in CATEGORIES},
        min_passages=values["min_passages"],
        max_passages=settings.context.max_passages,
        passage_tokens=math.ceil(settings.chunking.chunk_size * TOKENS_PER_WORD),
        history_mode=values["history_mode"],
        follow_up_rewrite=bool(values["follow_up_rewrite"]),
    )


@dataclass(frozen=True)
class ContextItem:
    """Something competing for the budget (an Attachment's text, a passage found in one), with its size."""

    value: Any
    tokens: int


@dataclass
class Assembly:
    """What fits: the first ``passages`` ranked passages, the history from ``history_from`` on (newest kept), and the
    Attachments at ``attachments`` (indexes, in order)."""

    passages: int
    history_from: int
    attachments: List[int] = field(default_factory=list)


def assemble(budget: ContextBudget, room: int, passages: Sequence[int], history: Sequence[int], attachments: Sequence[int]) -> Assembly:
    """Choose what to send within ``room`` tokens, given each item's size: passages best first, history oldest first,
    Attachments in order.

    Each category gets its share, and a share one leaves unused goes to the others. Over budget, the lowest-ranked
    passages go first, but never below the minimum passage count; then the oldest turns; then Attachments.
    """
    allowance = _allowances(room, {"passages": sum(passages), "history": sum(history), "attachments": sum(attachments)}, budget.shares)

    kept_passages = _prefix(passages, allowance["passages"])
    history_from = len(history) - _prefix(list(reversed(history)), allowance["history"])
    kept_attachments = _greedy(attachments, allowance["attachments"], [])

    kept_passages = max(kept_passages, min(budget.min_passages, len(passages)))

    def used() -> int:
        return sum(passages[:kept_passages]) + sum(history[history_from:]) + sum(attachments[i] for i in kept_attachments)

    while used() > room and history_from < len(history):
        history_from += 1
    while used() > room and kept_attachments:
        kept_attachments.pop()

    # Whole items leave some of each allowance unused: give it out in the reverse of the trim order.
    kept_attachments = sorted(_greedy(attachments, room - used() + sum(attachments[i] for i in kept_attachments), kept_attachments))
    left = room - used()
    while history_from > 0 and history[history_from - 1] <= left:
        history_from -= 1
        left -= history[history_from]
    while kept_passages < len(passages) and passages[kept_passages] <= left:
        left -= passages[kept_passages]
        kept_passages += 1
    return Assembly(kept_passages, history_from, kept_attachments)


def passage_tokens(chunk: Dict[str, Any]) -> int:
    return estimate_tokens(f"{chunk.get('title') or ''} {chunk.get('section_title') or ''}\n{chunk.get('chunk_text') or ''}") + 8


def system_prompt_tokens(system_prompt: Optional[str]) -> int:
    """The size of the system prompt the model is given: the Application's own, else the platform's default."""
    return estimate_tokens(system_prompt or _default_system_prompt())


# How a Conversation summary is given to the model: as the oldest earlier turn, said in the assistant's voice.
SUMMARY_LEAD = "Summary of our earlier conversation:"


def summary_turn(summary: str) -> Dict[str, str]:
    return {"role": "assistant", "content": f"{SUMMARY_LEAD}\n{summary}"}


def message_tokens(message: Dict[str, str]) -> int:
    return estimate_tokens(message.get("content") or "") + 4


def _allowances(room: int, demands: Dict[str, int], shares: Dict[str, int]) -> Dict[str, int]:
    """Split ``room`` by ``shares``; what a category does not need is shared out among those that need more."""
    allowance = {category: 0 for category in demands}
    wanting = [category for category in demands if demands[category] > 0]
    left = room
    while left > 0 and wanting:
        weights = {category: shares.get(category, 0) for category in wanting}
        total = sum(weights.values())
        if total == 0:
            weights, total = {category: 1 for category in wanting}, len(wanting)
        offers = {category: left * weights[category] // total for category in wanting}
        satisfied = [category for category in wanting if allowance[category] + offers[category] >= demands[category]]
        if not satisfied:
            for category in wanting:
                allowance[category] += offers[category]
            break
        for category in satisfied:
            left -= demands[category] - allowance[category]
            allowance[category] = demands[category]
            wanting.remove(category)
    return allowance


def _prefix(sizes: Sequence[int], allowance: int) -> int:
    """How many leading items fit in ``allowance``."""
    count = 0
    for size in sizes:
        if size > allowance:
            break
        allowance -= size
        count += 1
    return count


def _greedy(sizes: Sequence[int], allowance: int, kept: List[int]) -> List[int]:
    """``kept`` plus, in order, each other item that still fits in ``allowance``."""
    kept = list(kept)
    allowance -= sum(sizes[i] for i in kept)
    for index, size in enumerate(sizes):
        if index not in kept and size <= allowance:
            kept.append(index)
            allowance -= size
    return kept


@lru_cache(maxsize=1)
def _default_system_prompt() -> str:
    return RAGPromptBuilder().system_prompt
