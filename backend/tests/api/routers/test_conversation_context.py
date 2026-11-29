"""Conversation summaries and the follow-up rewrite: the two extra calls a Conversation makes to the Application's model.

Runs the chat router over in-memory SQLite with a fake search index and a fake model that records each call (fixtures
in tests/chat_support.py). Tiny Context windows make history overflow easy to reach.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from src.auth import Role
from src.config import AuthSettings, ChunkingSettings, ContextSettings, Settings
from src.models.chat import ConversationHistorySummary
from src.services.chat.retention import purge_expired
from tests.api.routers.test_context_budget import completions, long_conversation, ranked_passages, sent, text  # noqa: F401
from tests.audit_support import events, opener
from tests.chat_support import ask, caller, stack, start_conversation, world  # noqa: F401

BASE = "/api/v1/chat/conversations"
SUMMARY = "SUMMARY: the user asked about annual leave; it is 25 days."
REWRITTEN = "Do unused annual leave days carry over to next year?"


def use_context(stack, **operator):
    settings = Settings(
        auth=AuthSettings(mode="jwt"), context=ContextSettings(**operator), chunking=ChunkingSettings(chunk_size=75)
    )
    stack.use_settings(settings)


def model_answers(stack, summary=SUMMARY, rewrite=REWRITTEN):
    """The fake model's replies to the summary and rewrite calls; a value that is an exception is raised instead."""

    def reply(prompt):
        value = summary if prompt.startswith("Summarise") else rewrite
        if isinstance(value, BaseException):
            raise value
        return value

    stack.llm.reply = reply


def calls(stack, kind):
    return [call for call in stack.llm.generate_calls if call["prompt"].startswith(kind)]


def overflowing(stack, world):
    """A Conversation whose earlier turns no longer all fit a 4096-token window."""
    use_context(stack, default_window=4096)
    ranked_passages(stack, world)
    return long_conversation(stack, world)


def history_sent(stack):
    return sent(stack)[0]


# --------------------------------------------------------------------------- #
# Conversation summaries
# --------------------------------------------------------------------------- #
def test_after_an_answer_that_overflows_history_the_next_turn_is_given_a_summary_in_place_of_the_oldest_turns(stack, world):
    model_answers(stack)
    conversation = overflowing(stack, world)
    assert calls(stack, "Summarise"), "history overflowed while the Conversation grew"
    assert "question0" in calls(stack, "Summarise")[0]["prompt"], "the oldest turns are what is summarised"

    done = ask(stack, conversation, "And next year?")[-1]

    history = history_sent(stack)
    assert history[0].startswith("Summary of our earlier conversation:") and SUMMARY in history[0]
    assert not [turn for turn in history[1:] if turn.startswith("question0 ")], "the summarised turns are not sent again"
    everything = [m["content"] for m in stack.http.get(f"{BASE}/{conversation}").json()["messages"]][:-2]
    assert history[1:] == everything[-len(history[1:]) :], "then the newest turns, oldest first"
    assert done["type"] == "done" and done["summarised"] is True


def test_the_summary_is_written_by_the_applications_own_model_and_told_its_window(stack, world):
    model_answers(stack)
    overflowing(stack, world)

    call = calls(stack, "Summarise")[-1]
    assert call["model"] == "served" and call["options"]["num_ctx"] == 4096


def test_the_summary_rolls_forward_as_more_turns_fall_out(stack, world):
    model_answers(stack, summary="FIRST SUMMARY")
    conversation = overflowing(stack, world)
    model_answers(stack, summary="ROLLED SUMMARY")
    before = len(calls(stack, "Summarise"))
    for turn in range(4):
        ask(stack, conversation, text(100, f"later{turn}"))

    rolled = calls(stack, "Summarise")[before]
    assert "FIRST SUMMARY" in rolled["prompt"], "the new summary is written from the previous one"
    assert "later0" not in rolled["prompt"] and "question0" not in rolled["prompt"], "only the turns that fell out since"
    ask(stack, conversation, "And next year?")
    assert "ROLLED SUMMARY" in history_sent(stack)[0]


def test_a_summary_too_large_for_what_is_left_is_dropped_and_the_newest_turns_still_fit(stack, world):
    model_answers(stack, summary=text(2000, "SUMMARY"))  # clipped to its cap: a third of a 4096 window's history share
    conversation = overflowing(stack, world)
    use_context(stack, default_window=2048)  # the operator moved to a smaller window since

    frames = ask(stack, conversation, text(600, "long question"))

    history = history_sent(stack)
    assert history and not history[0].startswith("Summary of"), "the summary went, the newest turns stayed"
    assert "summarised" not in frames[-1]


@pytest.mark.parametrize("failure", [RuntimeError("model down"), "slow"])
def test_a_failing_or_slow_summary_leaves_the_answer_alone_and_the_next_turn_trims_instead(stack, world, failure):
    if failure == "slow":

        async def slow():
            await asyncio.sleep(1)
            return SUMMARY

        failure = None
        stack.llm.reply = lambda prompt: slow() if prompt.startswith("Summarise") else ""
    else:
        model_answers(stack, summary=failure)
    use_context(stack, default_window=4096, summary_timeout_seconds=0.05)
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world)  # every answer arrives, though each summary call fails
    assert calls(stack, "Summarise")

    frames = ask(stack, conversation, "And next year?")

    assert "".join(f["content"] for f in frames if f["type"] == "delta") == "25 days."
    history = history_sent(stack)
    assert not history[0].startswith("Summary of"), "no summary was stored"
    assert frames[-1]["turns_trimmed"] > 0 and "summarised" not in frames[-1]


def test_history_mode_window_never_summarises(stack, world):
    model_answers(stack)
    stack.act_as(caller("root", "staff", roles=(Role.ADMIN, Role.QUERIER)))
    patched = stack.http.patch(f"/api/v1/applications/{world.apps['Handbook']}", json={"context": {"history_mode": "window"}})
    assert patched.status_code == 200, patched.text
    stack.act_as(caller("alice", "staff"))
    conversation = overflowing(stack, world)

    done = ask(stack, conversation, "And next year?")[-1]

    assert calls(stack, "Summarise") == []
    assert "summarised" not in done and done["turns_trimmed"] > 0


def summaries(world):
    with world.factory() as session:
        return session.query(ConversationHistorySummary).all()


def test_deleting_a_conversation_removes_its_summary(stack, world):
    model_answers(stack)
    conversation = overflowing(stack, world)
    assert len(summaries(world)) == 1

    assert stack.http.delete(f"{BASE}/{conversation}").status_code == 204

    assert summaries(world) == []


def test_the_retention_purge_removes_a_conversations_summary(stack, world):
    model_answers(stack)
    overflowing(stack, world)
    assert len(summaries(world)) == 1

    purged = purge_expired(opener(world.factory), days=30, now=datetime.now(timezone.utc) + timedelta(days=31))

    assert purged == 1 and summaries(world) == []


@pytest.mark.parametrize("roles", [(Role.QUERIER,), (Role.ADMIN, Role.QUERIER)], ids=["querier", "admin"])
def test_nobody_but_the_owner_can_cause_the_summary_to_be_read_and_no_api_returns_it(stack, world, roles):
    model_answers(stack)
    conversation = overflowing(stack, world)
    asked = len(stack.llm.stream_calls)

    stack.act_as(caller("mallory", "staff", roles=roles))
    assert stack.http.post(f"{BASE}/{conversation}/messages", json={"query": "continue"}).status_code == 404
    assert len(stack.llm.stream_calls) == asked
    stack.act_as(caller("root", roles=(Role.ADMIN, Role.QUERIER)))
    counts = stack.http.get("/api/v1/chat-admin/conversation-counts")
    stack.act_as(caller("alice", "staff"))
    owners_view = stack.http.get(f"{BASE}/{conversation}")

    for response in (counts, owners_view, stack.http.get(BASE)):
        assert response.status_code == 200 and SUMMARY not in response.text


# --------------------------------------------------------------------------- #
# Follow-up rewrite
# --------------------------------------------------------------------------- #
def follow_up(stack, world, question="and does it carry over?"):
    conversation = start_conversation(stack, world)["id"]
    ask(stack, conversation, "How much leave?")
    frames = ask(stack, conversation, question)
    return conversation, frames


def searched(stack):
    return stack.index.search_unified.call_args.kwargs["query"]


def test_a_follow_up_is_searched_with_the_rewritten_standalone_question(stack, world):
    model_answers(stack)

    follow_up(stack, world)

    assert searched(stack) == REWRITTEN
    [call] = calls(stack, "Rewrite")
    assert "How much leave?" in call["prompt"] and "and does it carry over?" in call["prompt"]
    assert stack.llm.stream_calls[-1]["query"] == "and does it carry over?", "the model still answers the question as asked"


def test_the_rewrite_uses_the_applications_own_model(stack, world):
    model_answers(stack)
    use_context(stack, default_window=12288)

    follow_up(stack, world)

    [call] = calls(stack, "Rewrite")
    assert call["model"] == "served" and call["options"]["num_ctx"] == 12288


@pytest.mark.parametrize("failure", ["error", "slow", "empty"])
def test_a_failing_or_slow_rewrite_falls_back_to_the_previous_question_and_the_answer_still_arrives(stack, world, failure):
    async def slow():
        await asyncio.sleep(1)
        return REWRITTEN

    replies = {"error": RuntimeError("model down"), "slow": None, "empty": ""}
    model_answers(stack, rewrite=replies[failure])
    if failure == "slow":
        stack.llm.reply = lambda prompt: slow() if prompt.startswith("Rewrite") else SUMMARY
    use_context(stack, rewrite_timeout_seconds=0.05)

    _, frames = follow_up(stack, world)

    assert calls(stack, "Rewrite")
    assert searched(stack) == "How much leave?\nand does it carry over?"
    assert "".join(f["content"] for f in frames if f["type"] == "delta") == "25 days."


def test_with_rewrite_off_no_rewrite_call_is_made(stack, world):
    model_answers(stack)
    stack.act_as(caller("root", "staff", roles=(Role.ADMIN, Role.QUERIER)))
    stack.http.patch(f"/api/v1/applications/{world.apps['Handbook']}", json={"context": {"follow_up_rewrite": False}})
    stack.act_as(caller("alice", "staff"))

    follow_up(stack, world)

    assert calls(stack, "Rewrite") == []
    assert searched(stack) == "How much leave?\nand does it carry over?"


def test_the_first_message_is_searched_as_asked_without_a_rewrite_call(stack, world):
    model_answers(stack)

    ask(stack, start_conversation(stack, world)["id"], "How much leave?")

    assert calls(stack, "Rewrite") == []
    assert searched(stack) == "How much leave?"


def test_the_rewritten_question_is_not_recorded_in_the_audit_log(stack, world):
    model_answers(stack)

    follow_up(stack, world)

    recorded = [repr(vars(event)) for event in events(world.factory)]
    assert recorded and not [event for event in recorded if REWRITTEN in event]


# --------------------------------------------------------------------------- #
# Telemetry and Audit: counts and settings, never text
# --------------------------------------------------------------------------- #
@pytest.fixture
def telemetry(stack):
    """Telemetry on for the chat stack, as main.py turns it on, kept in memory and strict about labels."""
    from src.middleware.telemetry import TelemetryMiddleware
    from src.services.telemetry import InMemoryTelemetry

    recorded = InMemoryTelemetry()
    stack.app.add_middleware(TelemetryMiddleware)
    stack.app.state.telemetry = recorded
    yield recorded
    recorded.shutdown()


def test_telemetry_counts_tokens_per_category_trimmed_turns_summaries_and_rewrites_per_application(stack, world, telemetry):
    model_answers(stack, rewrite=RuntimeError("model down"))
    conversation = overflowing(stack, world)
    ask(stack, conversation, "And next year?")

    labels = {"application": "handbook"}  # the slug
    for category in ("system_prompt", "question", "passages", "history"):
        assert telemetry.total("rag.context.tokens", category=category, **labels) > 0, category
    assert telemetry.value("rag.context.tokens", category="question", **labels) == 13, "one observation per answer"
    assert telemetry.value("rag.context.turns_trimmed", **labels) > 0
    assert telemetry.value("rag.context.summaries", outcome="generated", **labels) > 0
    assert telemetry.value("rag.context.rewrites", outcome="fallback", **labels) == 12, "every follow-up fell back"
    assert telemetry.value("rag.context.rewrites", outcome="rewritten", **labels) == 0


def test_a_failed_summary_is_counted_as_failed(stack, world, telemetry):
    model_answers(stack, summary=RuntimeError("model down"))

    overflowing(stack, world)

    assert telemetry.value("rag.context.summaries", outcome="failed", application="handbook") > 0
    assert telemetry.value("rag.context.summaries", outcome="generated") == 0


def test_telemetry_never_holds_conversation_summary_or_rewritten_text(stack, world, telemetry):
    model_answers(stack)
    conversation = overflowing(stack, world)
    ask(stack, conversation, "And next year?")

    assert telemetry.value("rag.context.rewrites", outcome="rewritten") > 0
    for _, _, value in telemetry.labels_and_attributes():
        assert SUMMARY not in str(value) and REWRITTEN not in str(value) and "lorem" not in str(value)


def test_the_audit_event_for_an_answer_records_the_budget_that_applied_and_no_summary_or_rewritten_text(stack, world):
    model_answers(stack)
    conversation = overflowing(stack, world)
    ask(stack, conversation, "And next year?")

    answers = [event for event in events(world.factory) if event.details and "context" in event.details]
    assert len(answers) == 13
    assert answers[-1].details["context"] == {
        "window": 4096,
        "usable_fraction": 0.6,
        "split": {"passages": 50, "history": 30, "attachments": 20},
        "min_passages": 3,
        "history_mode": "summary",
    }
    recorded = repr([vars(event) for event in events(world.factory)])
    assert SUMMARY not in recorded and REWRITTEN not in recorded


@pytest.mark.parametrize("stream", [False, True])
def test_a_v1_answer_is_counted_and_audited_with_its_budget_too(completions, world, telemetry, stream):
    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": text(100, f"turn{i}")} for i in range(60)]
    body = {"model": "handbook", "messages": [*turns, {"role": "user", "content": "And next year?"}], "stream": stream}

    assert completions.http.post("/v1/chat/completions", json=body).status_code == 200

    assert telemetry.value("rag.context.tokens", application="handbook", category="history") == 1
    assert telemetry.value("rag.context.turns_trimmed", application="handbook") > 0
    assert completions.llm.generate_calls == [], "the stateless endpoint neither rewrites nor summarises"
    [event] = [event for event in events(world.factory) if event.details and "context" in event.details]
    assert event.details["context"]["window"] == 8192


def test_a_telemetry_collector_that_is_down_never_affects_an_answer(stack, world):
    from opentelemetry.sdk.trace.export import SpanExporter
    from src.middleware.telemetry import TelemetryMiddleware
    from src.services.telemetry import InMemoryTelemetry

    class Down(SpanExporter):
        def export(self, spans):
            raise ConnectionError("collector unreachable")

    stack.app.add_middleware(TelemetryMiddleware)
    stack.app.state.telemetry = InMemoryTelemetry(span_exporter=Down())
    model_answers(stack)
    conversation = overflowing(stack, world)

    frames = ask(stack, conversation, "And next year?")
    stack.app.state.telemetry.shutdown()

    assert "".join(f["content"] for f in frames if f["type"] == "delta") == "25 days."
    assert frames[-1]["summarised"] is True


def test_the_summary_written_after_an_answer_is_not_counted_in_the_requests_duration(stack, world, telemetry):
    async def slow():
        await asyncio.sleep(0.5)
        return SUMMARY

    use_context(stack, default_window=4096)
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world, turns=3)
    stack.llm.reply = lambda prompt: slow() if prompt.startswith("Summarise") else ""
    for turn in range(9):
        ask(stack, conversation, text(100, f"more{turn}"))
    assert len(calls(stack, "Summarise")) >= 1

    send = {"route": "/api/v1/chat/conversations/{conversation_id}/messages", "method": "POST"}
    assert telemetry.value("rag.http.request.duration", **send) == 12
    assert telemetry.total("rag.http.request.duration", **send) < 0.5, "the summary ran after the last byte was sent"
