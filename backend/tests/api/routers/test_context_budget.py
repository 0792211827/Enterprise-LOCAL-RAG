"""Context management: the Context window on a model configuration, and prompts assembled to an Application's Context budget.

Runs the chat and Application routers over in-memory SQLite with a fake search index and a fake model that records
each call (fixtures in tests/chat_support.py). Tiny Context windows make overflow easy to reach.
"""

import pytest
from src.auth import DisabledAuthenticator, Role
from src.config import AuthSettings, ChatSettings, ChunkingSettings, ContextSettings, Settings
from src.models.application import RAGApplication
from src.routers import chat_completions
from tests.chat_support import ask, caller, stack, start_conversation, world  # noqa: F401

APPLICATIONS = "/api/v1/applications"


@pytest.fixture
def admin(stack):
    stack.act_as(caller("root", "staff", roles=(Role.ADMIN, Role.QUERIER)))
    return stack


def use_context(stack, **operator):
    # Chunks of 75 words, about 100 tokens: the size of the passages ranked_passages returns.
    settings = Settings(auth=AuthSettings(mode="jwt"), context=ContextSettings(**operator), chunking=ChunkingSettings(chunk_size=75))
    stack.use_settings(settings)


# --------------------------------------------------------------------------- #
# Context window on the model configuration
# --------------------------------------------------------------------------- #
def test_a_model_configuration_records_its_context_window_and_blank_clears_it(admin, world):
    url = f"{APPLICATIONS}/{world.apps['Handbook']}"
    assert admin.http.get(url).json()["model_configuration"]["context_window"] is None

    saved = admin.http.patch(url, json={"context_window": 131072})
    assert saved.status_code == 200, saved.text
    assert saved.json()["model_configuration"]["context_window"] == 131072
    assert admin.http.get(url).json()["model_configuration"]["context_window"] == 131072

    cleared = admin.http.patch(url, json={"context_window": None})
    assert cleared.json()["model_configuration"]["context_window"] is None


def test_a_new_application_can_be_created_with_a_context_window(admin):
    created = admin.http.post(APPLICATIONS, json={"name": "Big", "context_window": 32768})
    assert created.status_code == 201, created.text
    assert created.json()["model_configuration"]["context_window"] == 32768


@pytest.mark.parametrize("window", [0, -5, 262145])
def test_a_context_window_outside_the_operators_limits_is_rejected_naming_the_limit(admin, world, window):
    use_context(admin, max_window=262144)
    url = f"{APPLICATIONS}/{world.apps['Handbook']}"

    patched = admin.http.patch(url, json={"context_window": window})
    created = admin.http.post(APPLICATIONS, json={"name": "Bad", "context_window": window})

    for response in (patched, created):
        assert response.status_code == 422, response.text
        assert "262144" in response.text and "CONTEXT__MAX_WINDOW" in response.text
    assert admin.http.get(url).json()["model_configuration"]["context_window"] is None
    assert "Bad" not in {a["name"] for a in admin.http.get(APPLICATIONS).json()}


def test_the_chat_model_is_told_the_recorded_window(admin, world):
    admin.http.patch(f"{APPLICATIONS}/{world.apps['Handbook']}", json={"context_window": 65536})
    admin.act_as(caller("alice", "staff"))
    ask(admin, start_conversation(admin, world)["id"])

    assert admin.llm.stream_calls[-1]["context_window"] == 65536


def test_without_a_recorded_window_the_chat_model_is_told_the_operators_default(stack, world):
    use_context(stack, default_window=12288)
    ask(stack, start_conversation(stack, world)["id"])

    assert stack.llm.stream_calls[-1]["context_window"] == 12288


# --------------------------------------------------------------------------- #
# Prompts assembled to the Context budget
# --------------------------------------------------------------------------- #
WORDS = "lorem ipsum dolor sit amet "  # 27 characters, about 7 tokens


def text(tokens: int, tag: str = "") -> str:
    """About ``tokens`` tokens of filler (4 characters each), tagged so it can be found again."""
    return (tag + " " + WORDS * (tokens * 4 // len(WORDS) + 1))[: tokens * 4]


def ranked_passages(stack, world, count=40, tokens=100):
    """The search index returns as many passages as asked for, best first, each about ``tokens`` long."""
    hits = [
        {
            "chunk_id": f"c{rank}",
            "chunk_text": text(tokens, f"passage{rank}"),
            "title": "hr doc",
            "document_id": world.docs["hr"],
            "knowledge_base_id": world.kbs["hr"],
            "chunk_index": rank,
            "score": 1.0 - rank / 100,
        }
        for rank in range(count)
    ]
    stack.index.search_unified.side_effect = lambda **kw: {"hits": hits[: kw["size"]], "total": len(hits)}


def long_conversation(stack, world, turns=12, tokens=100):
    conversation = start_conversation(stack, world)
    for turn in range(turns):
        ask(stack, conversation["id"], text(tokens, f"question{turn}"))
    return conversation["id"]


def sent(stack):
    call = stack.llm.stream_calls[-1]
    return [m["content"] for m in call.get("history") or []], call["chunks"]


def test_a_tiny_window_gets_only_the_newest_turns_that_fit_and_a_large_one_gets_more_turns_and_passages(stack, world):
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world)
    everything = [m["content"] for m in stack.http.get(f"/api/v1/chat/conversations/{conversation}").json()["messages"]]

    use_context(stack, default_window=4096)
    ask(stack, conversation, "And next year?")
    small_history, small_passages = sent(stack)

    use_context(stack, default_window=65536)
    ask(stack, conversation, "And next year?")
    large_history, large_passages = sent(stack)

    assert 0 < len(small_history) < len(large_history)
    assert small_history == everything[-len(small_history) :], "the newest turns, oldest first"
    assert small_history[0].startswith(("question", "25 days"))
    assert len(large_passages) > len(small_passages) >= 3
    assert [c["chunk_text"][:9] for c in large_passages[:3]] == ["passage0 ", "passage1 ", "passage2 "]


def test_a_share_one_category_does_not_use_flows_to_the_others(stack, world):
    use_context(stack, default_window=8192)
    ranked_passages(stack, world)
    ask(stack, start_conversation(stack, world)["id"])
    _, passages_alone = sent(stack)

    conversation = long_conversation(stack, world, tokens=300)
    ask(stack, conversation, "And next year?")
    _, passages_beside_history = sent(stack)
    assert len(passages_alone) > len(passages_beside_history), "no history: its share went to passages"

    ranked_passages(stack, world, count=1)
    ask(stack, conversation, "And next year?")
    history_beside_one_passage, _ = sent(stack)
    ranked_passages(stack, world)
    ask(stack, conversation, "And next year?")
    history_beside_many, _ = sent(stack)
    assert len(history_beside_one_passage) > len(history_beside_many), "one passage: its share went to history"


def test_the_last_event_says_how_many_earlier_messages_were_left_out(stack, world):
    use_context(stack, default_window=4096)
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world, turns=3)
    assert "turns_trimmed" not in ask(stack, conversation, "Short?")[-1], "everything still fits"

    for turn in range(10):
        ask(stack, conversation, text(100, f"more{turn}"))
    done = ask(stack, conversation, "And next year?")[-1]
    history, _ = sent(stack)
    total = len(stack.http.get(f"/api/v1/chat/conversations/{conversation}").json()["messages"]) - 2
    assert done["type"] == "done" and done["turns_trimmed"] == total - len(history) > 0


def test_an_agentic_application_never_says_messages_were_trimmed(stack, world):
    stack.use_settings(Settings(auth=AuthSettings(mode="jwt"), chat=ChatSettings(history_messages=2)))
    conversation = long_conversation(stack, world, turns=3)
    with world.factory() as session:
        session.get(RAGApplication, world.apps["Handbook"]).rag_strategy = "agentic"
        session.commit()

    done = ask(stack, conversation, "And next year?")[-1]
    assert done["type"] == "done" and "turns_trimmed" not in done


def test_the_system_prompt_and_question_are_never_cut(stack, world):
    use_context(stack, default_window=2048)
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world, turns=4)
    question = text(900, "question")
    ask(stack, conversation, question)

    call = stack.llm.stream_calls[-1]
    assert call["query"] == question and call["system_prompt"] == "SECRET PROMPT"
    assert not call.get("history") and len(call["chunks"]) == 3, "everything else trimmed, down to the minimum passages"


def test_a_question_too_long_for_the_budget_is_refused_clearly_and_nothing_is_generated(stack, world):
    use_context(stack, default_window=1024)
    conversation = start_conversation(stack, world)["id"]

    response = stack.http.post(f"/api/v1/chat/conversations/{conversation}/messages", json={"query": text(1000)})

    assert response.status_code == 422
    assert "too long" in response.json()["detail"]
    assert stack.llm.stream_calls == []
    assert stack.http.get(f"/api/v1/chat/conversations/{conversation}").json()["messages"] == []


# --------------------------------------------------------------------------- #
# Context settings on the Application
# --------------------------------------------------------------------------- #
DEFAULTS = {
    "usable_fraction": 0.6,
    "passages_share": 50,
    "history_share": 30,
    "attachments_share": 20,
    "min_passages": 3,
    "history_mode": "summary",
    "follow_up_rewrite": True,
}


def test_the_operators_defaults_and_caps_are_offered_for_a_new_application(admin):
    use_context(admin, default_window=16384, max_window=131072, max_usable_fraction=0.8, max_passages=20, default_min_passages=4)

    response = admin.http.get(f"{APPLICATIONS}/context-defaults")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "context": {**DEFAULTS, "min_passages": 4},
        "default_window": 16384,
        "max_window": 131072,
        "max_usable_fraction": 0.8,
        "max_passages": 20,
    }


def test_history_mode_and_follow_up_rewrite_are_saved_and_an_unknown_mode_is_rejected(admin, world):
    url = f"{APPLICATIONS}/{world.apps['Handbook']}"

    saved = admin.http.patch(url, json={"context": {"history_mode": "window", "follow_up_rewrite": False}})

    assert saved.status_code == 200, saved.text
    assert admin.http.get(url).json()["context"] == {**DEFAULTS, "history_mode": "window", "follow_up_rewrite": False}
    refused = admin.http.patch(url, json={"context": {"history_mode": "everything"}})
    assert refused.status_code == 422
    assert admin.http.get(url).json()["context"]["history_mode"] == "window"


def test_an_application_that_never_set_context_settings_reads_the_operators_defaults(admin, world):
    assert admin.http.get(f"{APPLICATIONS}/{world.apps['Handbook']}").json()["context"] == DEFAULTS


def test_context_settings_are_saved_on_the_application_and_shape_its_prompts(admin, world):
    url = f"{APPLICATIONS}/{world.apps['Handbook']}"
    saved = admin.http.patch(url, json={"context": {"min_passages": 6}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["context"] == {**DEFAULTS, "min_passages": 6}
    created = admin.http.post(APPLICATIONS, json={"name": "Chatty", "context": {"passages_share": 20, "history_share": 70, "attachments_share": 10}})
    assert created.json()["context"] == {**DEFAULTS, "passages_share": 20, "history_share": 70, "attachments_share": 10}

    use_context(admin, default_window=2048)
    ranked_passages(admin, world)
    ask(admin, start_conversation(admin, world)["id"], text(900, "question"))
    assert len(sent(admin)[1]) == 6


@pytest.mark.parametrize(
    "context, limit",
    [
        ({"usable_fraction": 0.95}, "CONTEXT__MAX_USABLE_FRACTION"),
        ({"usable_fraction": 0}, "CONTEXT__MAX_USABLE_FRACTION"),
        ({"passages_share": 60}, "add up to 100"),
        ({"min_passages": 11}, "CONTEXT__MAX_PASSAGES"),
    ],
)
def test_context_settings_outside_the_operators_limits_are_rejected_naming_the_limit(admin, world, context, limit):
    use_context(admin, max_usable_fraction=0.9, max_passages=10)
    url = f"{APPLICATIONS}/{world.apps['Handbook']}"

    patched = admin.http.patch(url, json={"context": context})
    created = admin.http.post(APPLICATIONS, json={"name": "Bad", "context": context})

    for response in (patched, created):
        assert response.status_code == 422, response.text
        assert limit in response.text
    assert admin.http.get(url).json()["context"] == DEFAULTS


def test_over_budget_passages_go_down_to_the_minimum_then_the_oldest_turns_then_attachments(stack, world):
    use_context(stack, default_window=940)  # about 400 tokens left after the system prompt and question
    ranked_passages(stack, world)
    conversation = long_conversation(stack, world, turns=3)
    attached = stack.http.post(
        f"/api/v1/chat/conversations/{conversation}/attachments", files={"file": ("notes.txt", text(50, "ATTACHED").encode())}
    )
    assert attached.status_code == 201, attached.text

    ask(stack, conversation, text(100, "question"))

    history, passages = sent(stack)
    assert len(passages) == 3
    assert not [turn for turn in history if turn.startswith("question")], "earlier questions trimmed"
    assert "ATTACHED" in stack.llm.stream_calls[-1]["query"]


# --------------------------------------------------------------------------- #
# The OpenAI-compatible endpoint honours the caller's messages
# --------------------------------------------------------------------------- #
@pytest.fixture
def completions(stack):
    """``/v1/chat/completions`` mounted beside the chat routers, called without credentials (auth off)."""
    stack.app.include_router(chat_completions.router)
    stack.app.state.authenticator = DisabledAuthenticator()
    stack.use_settings(completions_settings())
    return stack


def completions_settings(**operator):
    return Settings(auth=AuthSettings(mode="disabled"), context=ContextSettings(**operator), chunking=ChunkingSettings(chunk_size=75))


def complete(stack, messages, stream=False):
    response = stack.http.post("/v1/chat/completions", json={"model": "handbook", "messages": messages, "stream": stream})
    return response


def model_call(stack, stream):
    call = (stack.llm.stream_calls if stream else stack.llm.answer_calls)[-1]
    return call, [(m["role"], m["content"]) for m in call.get("history") or []]


TRANSCRIPT = [
    {"role": "system", "content": "Answer in French."},
    {"role": "user", "content": "How much annual leave do I get?"},
    {"role": "assistant", "content": "25 days."},
    {"role": "user", "content": "Can I carry it over?"},
    {"role": "assistant", "content": "Up to five days."},
    {"role": "user", "content": "And next year?"},
]


@pytest.mark.parametrize("stream", [False, True])
def test_earlier_turns_of_the_callers_messages_reach_the_model_as_history_in_order(completions, world, stream):
    response = complete(completions, TRANSCRIPT, stream)

    assert response.status_code == 200, response.text
    call, history = model_call(completions, stream)
    assert call["query"] == "And next year?"
    assert history == [
        ("user", "How much annual leave do I get?"),
        ("assistant", "25 days."),
        ("user", "Can I carry it over?"),
        ("assistant", "Up to five days."),
    ]
    assert call["system_prompt"] == "SECRET PROMPT\n\nAnswer in French."


@pytest.mark.parametrize("stream", [False, True])
def test_an_oversized_transcript_loses_its_oldest_turns_and_keeps_the_system_message_and_question(completions, world, stream):
    completions.use_settings(completions_settings(default_window=2048))
    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": text(100, f"turn{i}")} for i in range(20)]
    messages = [{"role": "system", "content": "Answer in French."}, *turns, {"role": "user", "content": "And next year?"}]

    response = complete(completions, messages, stream)

    assert response.status_code == 200, response.text
    call, history = model_call(completions, stream)
    assert call["query"] == "And next year?" and call["system_prompt"] == "SECRET PROMPT\n\nAnswer in French."
    assert 0 < len(history) < len(turns)
    assert [content for _, content in history] == [t["content"] for t in turns[-len(history) :]], "the newest turns, in order"


@pytest.mark.parametrize("stream", [False, True])
def test_a_question_too_long_for_the_budget_is_a_clear_openai_error_and_nothing_is_generated(completions, world, stream):
    completions.use_settings(completions_settings(default_window=1024))

    response = complete(completions, [{"role": "user", "content": text(1000)}], stream)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "context_length_exceeded" and "too long" in error["message"]
    assert completions.llm.stream_calls == [] and completions.llm.answer_calls == []


def test_the_playground_sends_the_model_what_the_endpoint_does_for_the_same_question(completions, world):
    completions.use_settings(completions_settings(default_window=65536))
    ranked_passages(completions, world)
    completions.act_as(caller("root", "staff", roles=(Role.ADMIN, Role.QUERIER)))

    complete(completions, [{"role": "user", "content": "How much leave?"}])
    asked = completions.http.post(f"{APPLICATIONS}/{world.apps['Handbook']}/ask", json={"query": "How much leave?"})

    assert asked.status_code == 200, asked.text
    endpoint, playground = completions.llm.answer_calls
    assert len(playground["chunks"]) == len(endpoint["chunks"]) > 3, "both scale passages to the budget"

    completions.use_settings(completions_settings(default_window=1024))
    refused = completions.http.post(f"{APPLICATIONS}/{world.apps['Handbook']}/ask", json={"query": text(1000)})
    assert refused.status_code == 422 and "too long" in refused.json()["detail"]
    assert len(completions.llm.answer_calls) == 2
