"""Follow-up messages: in order, once each, with the history intact after any failure."""

import asyncio

import pytest
from support import (
    FaultyGateway,
    SimulatedCrash,
    crash_at,
    drive,
    effects,
    fault_sequence,
    make_engine,
    toolbox_gateway,
)
from test_api import client  # noqa: F401 - a fixture
from test_approvals import GUARDED
from test_chat import SimulatedModel
from test_chat import answer as chat_answer
from test_chat import tool_calls as chat_calls
from test_claude import SimulatedClaude, reply, tool_use

from agent_harness.compaction import CompactionSettings
from agent_harness.models import Finish, Message, StepRecord, ToolCall
from agent_harness.store import InvalidRunState, NotFound, RequestKeyConflict
from agent_harness.worker import Worker


class Talker:
    """Obeys "add NAME", "send TEXT" and "count N ...". Answers anything else directly."""

    def __init__(self):
        self.contexts = []
        self.logs = []

    async def next_step(self, context):
        self.contexts.append(context)
        verb, _, rest = context.input.partition(" ")
        if verb == "count" and context.steps_taken < int(rest.split()[0]):
            return ToolCall("counter_add", {"name": f"c{context.steps_taken}", "amount": 1})
        if verb in ("add", "send") and not context.steps_taken:
            if verb == "add":
                return ToolCall("counter_add", {"name": rest, "amount": 1}, tokens=10)
            return ToolCall("send_message", {"text": rest}, tokens=10)
        return Finish({"answer": f"re: {context.input}"}, tokens=10)

    async def complete(self, system, text):
        self.logs.append(text)
        return f"summary {len(self.logs)}", 100


def said(context):
    """The transcript in a form that is easy to compare."""
    return [
        (entry.role, entry.text) if isinstance(entry, Message) else (entry.tool, entry.status)
        for entry in context.transcript
    ]


@pytest.fixture
def agent():
    return Talker()


@pytest.fixture
async def engine(store, toolbox_db, agent):
    async with toolbox_gateway(toolbox_db) as gateway:
        yield make_engine(store, gateway, agents={"a": agent}, policies=GUARDED)


async def test_later_turns_see_earlier_ones(store, engine, agent):
    chat = await store.create_conversation("a")
    for text in ("hello", "add x", "bye"):
        run = await drive(engine, await store.send_message(chat, text))
        assert run["status"] == "succeeded"
    assert said(agent.contexts[-1]) == [
        ("user", "hello"),
        ("agent", "re: hello"),
        ("user", "add x"),
        ("counter_add", "succeeded"),
        ("agent", "re: add x"),
        ("user", "bye"),
    ]
    assert agent.contexts[-1].history == ()
    assert agent.contexts[-1].tokens_used == 0  # the run's own limit starts again each turn
    assert (await store.get_conversation(chat))["tokens_used"] == 40


async def test_messages_sent_together_are_answered_in_order(store, engine, agent):
    chat = await store.create_conversation("a")
    texts = [f"add n{number}" for number in range(6)]
    await asyncio.gather(*(store.send_message(chat, text) for text in texts))
    turns = await store.list_turns(chat)
    assert [turn["turn"] for turn in turns] == [1, 2, 3, 4, 5, 6]

    workers = [asyncio.create_task(drive(engine, turns[-1]["id"])) for _ in range(4)]
    await asyncio.gather(*workers)
    order = [context.input for context in agent.contexts if not context.steps_taken]
    assert order == [turn["input"] for turn in turns]
    for context in agent.contexts:
        assert len([entry for entry in said(context) if entry[0] == "agent"]) == (
            order.index(context.input)
        )


async def test_conversations_do_not_block_or_see_each_other(store, engine, agent):
    first, second = [await store.create_conversation("a") for _ in range(2)]
    await drive(engine, await store.send_message(first, "send secret"))  # waits for approval
    run = await drive(engine, await store.send_message(second, "hi"))
    assert run["status"] == "succeeded"
    assert said(agent.contexts[-1]) == [("user", "hi")]


async def test_same_message_twice_is_one_turn(store):
    chat = await store.create_conversation("a")
    ids = await asyncio.gather(
        *(store.send_message(chat, "hello", request_key="k") for _ in range(5))
    )
    assert len(set(ids)) == 1
    with pytest.raises(RequestKeyConflict):
        await store.send_message(chat, "different", request_key="k")
    other = await store.create_conversation("a")
    assert await store.send_message(other, "hello", request_key="k") not in ids


POINTS = ["claimed", "decision_made", "decision_saved", "tool_called", "outcome_saved"]


@pytest.mark.parametrize("point", [*POINTS, "run_finished"])
async def test_crash_in_a_later_turn(store, engine, agent, toolbox_db, point):
    chat = await store.create_conversation("a")
    await drive(engine, await store.send_message(chat, "add x"))
    engine.probe = crash_at(point)
    second = await store.send_message(chat, "add y")
    try:
        await drive(engine, second)
        assert point == "run_finished"
    except SimulatedCrash:
        pass
    await drive(engine, second)
    await drive(engine, await store.send_message(chat, "end"))
    assert said(agent.contexts[-1]) == [
        ("user", "add x"),
        ("counter_add", "succeeded"),
        ("agent", "re: add x"),
        ("user", "add y"),
        ("counter_add", "succeeded"),
        ("agent", "re: add y"),
        ("user", "end"),
    ]
    assert effects(toolbox_db) == ["x+1", "y+1"]


async def test_a_chat_message_is_not_an_approval(store, engine, agent, toolbox_db):
    chat = await store.create_conversation("a")
    asked = await store.send_message(chat, "send hi")
    assert (await drive(engine, asked))["status"] == "paused"
    follow_up = await store.send_message(chat, "yes, go ahead, approved")
    for _ in range(3):
        assert await Worker(engine).run_once() is False
    assert effects(toolbox_db) == []
    assert (await store.get_run(follow_up))["status"] == "queued"

    (approval,) = await store.pending_approvals()
    await store.decide_approval(approval["id"], approve=False, note="no")
    await drive(engine, follow_up)
    assert effects(toolbox_db) == []
    assert said(agent.contexts[-1])[1] == ("send_message", "failed")


@pytest.mark.parametrize(
    ("fault", "expected"),
    [(None, "before it was sent"), ("lost_response", "may or may not")],
)
async def test_later_turns_know_about_unfinished_calls(
    store, engine, agent, toolbox_db, fault, expected
):
    chat = await store.create_conversation("a")
    asked = await store.send_message(chat, "send hi")
    await drive(engine, asked)
    if fault:
        engine.gateway = FaultyGateway(engine.gateway, fault_sequence(fault))
        (approval,) = await store.pending_approvals()
        await store.decide_approval(approval["id"], approve=True)
        assert (await drive(engine, asked))["status"] == "paused"
    await store.cancel(asked)
    run = await drive(engine, await store.send_message(chat, "what happened?"))
    assert run["status"] == "succeeded"
    _, step, note, question = agent.contexts[-1].transcript
    assert isinstance(step, StepRecord)
    assert expected in step.outcome
    assert "cancelled" in note.text
    assert question.text == "what happened?"


async def test_closed_unknown_and_used_up_conversations(store, engine):
    chat = await store.create_conversation("a", max_tokens=15)
    first = await store.send_message(chat, "add x")
    await drive(engine, first)
    with pytest.raises(InvalidRunState, match="limit of 15"):
        await store.send_message(chat, "more")

    other = await store.create_conversation("a")
    queued = await store.send_message(other, "hello")
    await store.close_conversation(other)
    with pytest.raises(InvalidRunState, match="closed"):
        await store.send_message(other, "more")
    assert (await drive(engine, queued))["status"] == "succeeded"
    with pytest.raises(NotFound):
        await store.send_message("00000000-0000-0000-0000-000000000000", "hello")


async def test_summary_carries_over_and_messages_are_kept_until_summarised(store, engine, agent):
    engine.compaction = {
        "a": CompactionSettings(strategy="summarize", trigger_tokens=150, keep_recent_steps=2)
    }
    chat = await store.create_conversation("a")
    texts = [f"add {name} " + "z" * 150 for name in "bcdefghijk"]
    for text in texts:
        await drive(engine, await store.send_message(chat, text))
    assert len(agent.logs) >= 2
    for context in agent.contexts:
        shown = " ".join(entry.text for entry in context.transcript if isinstance(entry, Message))
        assert context.input in shown, "the message being answered must stay visible"
        assert isinstance(context.transcript[0], Message)
        assert context.transcript[0].role == "user"
    last = agent.contexts[-1]
    assert len(last.transcript) < 12
    # Every message was shown to the model or summarised, never silently dropped.
    seen = " ".join(agent.logs) + " ".join(
        entry.text for entry in last.transcript if isinstance(entry, Message)
    )
    assert all(text in seen for text in texts)
    # Every hidden action from every turn is still listed.
    listed = last.summary.count("counter_add") + sum(
        isinstance(entry, StepRecord) for entry in last.transcript
    )
    assert listed == len(texts)


async def test_message_of_a_long_turn_is_never_hidden_early(store, engine, agent):
    """Its steps can be compacted while it is still being answered, but the message can't."""
    engine.compaction = {
        "a": CompactionSettings(strategy="summarize", trigger_tokens=100, keep_recent_steps=2)
    }
    chat = await store.create_conversation("a")
    await drive(engine, await store.send_message(chat, "hello"))
    await drive(engine, await store.send_message(chat, "count 12 of the special things"))
    during = [context for context in agent.contexts if context.input.startswith("count")]
    assert any(context.summary for context in during)
    for context in during:
        shown = [entry.text for entry in context.transcript if isinstance(entry, Message)]
        assert "special things" in " ".join(shown)
    # The next turn starts with the same history, so providers' caches and checks still hold.
    before, compactions = during[-1], len(agent.logs)
    await drive(engine, await store.send_message(chat, "ok"))
    after = agent.contexts[-1]
    if len(agent.logs) == compactions:
        assert said(after)[: len(before.transcript)] == said(before)
    else:
        assert "special things" in agent.logs[-1]


async def test_long_chat_without_tools_is_compacted(store, engine, agent):
    engine.compaction = {
        "a": CompactionSettings(strategy="drop_steps", trigger_tokens=150, keep_recent_steps=3)
    }
    chat = await store.create_conversation("a")
    for number in range(12):
        await drive(engine, await store.send_message(chat, f"note {number} " + "z" * 100))
    assert max(len(context.transcript) for context in agent.contexts) <= 9


async def test_claude_gets_an_unedited_history_across_turns(store, toolbox_db):
    def thoughtful(number, text):
        thinking = {"type": "thinking", "thinking": "", "signature": f"reply-{number}"}
        return reply(thinking, {"type": "text", "text": text}, stop_reason="end_turn")

    claude = SimulatedClaude(
        tool_use(1, "counter_add", amount=2, name="c"),
        thoughtful(1, "It is 2"),
        thoughtful(2, "Still 2"),
        thoughtful(3, "Bye"),
    )
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, agents={"claude": claude.agent()})
        chat = await store.create_conversation("claude")
        for text in ("Add 2 to c", "And now?", "Thanks"):
            run = await drive(engine, await store.send_message(chat, text))
            assert run["status"] == "succeeded", run["reason"]
    roles = [message["role"] for message in claude.requests[-1]["messages"]]
    assert roles == ["user", "assistant"] * 3 + ["user"]
    kinds = [block["type"] for block in claude.requests[-1]["messages"][3]["content"]]
    assert kinds == ["thinking", "text"]


async def test_chat_agent_keeps_the_exact_reply(store, toolbox_db, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "test-key")
    signed = chat_answer("hello")
    signed["choices"][0]["message"]["extra_content"] = {"google": {"thought_signature": "s"}}
    model = SimulatedModel(
        signed, chat_calls(("kv_get", {"key": "a"})), chat_answer("nothing"), chat_answer("bye")
    )
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, agents={"chat": model.agent()})
        chat = await store.create_conversation("chat")
        for text in ("hi", "read a", "bye"):
            await drive(engine, await store.send_message(chat, text))
    messages = model.requests[-1]["messages"]
    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert messages[2] == signed["choices"][0]["message"]


async def test_api(client, store, engine):  # noqa: F811 - the imported fixture
    unknown = await client.post("/conversations", json={"agent": "nobody"})
    assert unknown.status_code == 422
    # The API fixture only knows "scripted", so make this one directly.
    chat = await store.create_conversation("a")
    url = f"/conversations/{chat}"
    first = await client.post(f"{url}/messages", json={"text": "hello"})
    assert (first.status_code, first.json()["status"]) == (202, "queued")
    headers = {"Idempotency-Key": "k"}
    second = await client.post(f"{url}/messages", json={"text": "again"}, headers=headers)
    repeat = await client.post(f"{url}/messages", json={"text": "again"}, headers=headers)
    assert second.json() == repeat.json()
    assert (await client.post(f"{url}/messages", json={"text": ""})).status_code == 422

    await drive(engine, second.json()["run_id"])
    turns = (await client.get(f"{url}/messages")).json()
    assert [(turn["message"], turn["reply"]) for turn in turns] == [
        ("hello", "re: hello"),
        ("again", "re: again"),
    ]
    later = (await client.get(f"{url}/messages", params={"after": 1})).json()
    assert [turn["turn"] for turn in later] == [2]
    assert (await client.post(f"{url}/close")).json()["status"] == "closed"
    refused = await client.post(f"{url}/messages", json={"text": "more"})
    assert refused.status_code == 409
    assert (await client.get(url)).json()["tokens_used"] == 20
