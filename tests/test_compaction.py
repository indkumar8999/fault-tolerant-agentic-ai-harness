"""Shortening the history must not lose facts, repeat actions, or break after a crash."""

import asyncio

import pytest
from support import (
    POLICIES,
    SETTINGS,
    SimulatedCrash,
    crash_at,
    drive,
    effects,
    make_engine,
    toolbox_gateway,
)
from test_approvals import GUARDED
from test_chat import SimulatedModel
from test_chat import answer as chat_answer
from test_chat import tool_calls as chat_calls
from test_claude import SimulatedClaude, tool_use
from test_claude import answer as claude_answer

from agent_harness.compaction import CLEARED, Compacted, CompactionRecord, CompactionSettings
from agent_harness.config import Config
from agent_harness.models import Finish, LeaseLost, RetryLater, ToolCall

BIG = "x" * 800  # about 200 tokens
SMALL_TRIGGER = {"trigger_tokens": 600, "keep_recent_steps": 2}


class Recorder:
    """Alternates big reads with counter changes, and records what it is shown."""

    def __init__(self, steps=10, summaries=()):
        self.steps = steps
        self.contexts = []
        self.logs = []
        self.summaries = list(summaries)

    async def next_step(self, context):
        self.contexts.append(context)
        n = context.steps_taken
        if n >= self.steps:
            return Finish(context.tokens_used)
        if n == 0:
            return ToolCall("kv_set", {"key": "big", "value": BIG}, tokens=10)
        if n % 2:
            return ToolCall("kv_get", {"key": "big"}, tokens=10)
        return ToolCall("counter_add", {"name": f"c{n}", "amount": 1}, tokens=10)

    async def complete(self, system, text):
        self.logs.append(text)
        reply = self.summaries.pop(0) if self.summaries else f"summary {len(self.logs)}"
        if isinstance(reply, Exception):
            raise reply
        return reply, 100


@pytest.fixture
def run_agent(store, toolbox_db):
    async def run(agent, strategy, *, probe=None, **settings):
        chosen = CompactionSettings(strategy=strategy, **{**SMALL_TRIGGER, **settings})
        async with toolbox_gateway(toolbox_db) as gateway:
            engine = make_engine(
                store, gateway, agents={"a": agent}, compaction={"a": chosen}, probe=probe
            )
            run_id = await store.submit("a", "the task")
            try:
                return await drive(engine, run_id)
            except SimulatedCrash:
                return await drive(engine, run_id)

    return run


async def test_off_by_default(store, run_agent):
    agent = Recorder()
    run = await run_agent(agent, "none")
    assert len(agent.contexts[-1].history) == 10
    assert agent.contexts[-1].summary is None
    assert await store.compactions(run["id"]) == []


@pytest.mark.parametrize("strategy", ["drop_steps", "summarize"])
async def test_old_steps_are_replaced(store, run_agent, toolbox_db, strategy):
    agent = Recorder()
    run = await run_agent(agent, strategy)
    assert run["status"] == "succeeded"
    last = agent.contexts[-1]
    assert 2 <= len(last.history) < 10
    assert last.history[-1].seq == 9
    assert last.steps_taken == 10
    # The database keeps everything, and nothing was done twice.
    assert len(await store.history(run["id"])) == 10
    assert len(effects(toolbox_db)) == 5


async def test_clear_results_keeps_the_calls(run_agent):
    agent = Recorder()
    await run_agent(agent, "clear_results")
    last = agent.contexts[-1]
    assert [step.seq for step in last.history] == list(range(10))
    assert last.summary is None
    assert last.history[1].outcome == CLEARED
    assert last.history[-1].outcome != CLEARED


async def test_each_summary_builds_on_the_last(run_agent):
    agent = Recorder(steps=14)
    await run_agent(agent, "summarize")
    assert len(agent.logs) >= 2
    assert "summary 1" in agent.logs[1]
    assert '"seq"' not in agent.logs[1]
    assert "summary 1" not in agent.contexts[-1].summary


async def test_actions_are_listed_even_if_the_summary_forgets_them(run_agent):
    agent = Recorder(summaries=["Nothing happened."] * 5)
    await run_agent(agent, "summarize")
    summary = agent.contexts[-1].summary
    assert 'counter_add {"amount": 1, "name": "c2"}: succeeded' in summary
    assert "kv_get" not in summary  # reads are safe to repeat
    assert len(summary) < 1500  # long arguments are cut


async def test_rejections_are_not_forgotten(store, toolbox_db):
    class Sender(Recorder):
        async def next_step(self, context):
            if context.steps_taken == 0:
                return ToolCall("send_message", {"text": "hi"})
            return await super().next_step(context)

    agent = Sender(steps=8)
    settings = {"a": CompactionSettings(strategy="drop_steps", trigger_tokens=100)}
    settings["a"] = settings["a"].model_copy(update={"keep_recent_steps": 1, "trigger_tokens": 60})
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(
            store, gateway, agents={"a": agent}, compaction=settings, policies=GUARDED
        )
        run_id = await store.submit("a", "the task")
        await drive(engine, run_id)
        (approval,) = await store.pending_approvals()
        await store.decide_approval(approval["id"], approve=False)
        await drive(engine, run_id)
    assert 'send_message {"text": "hi"}: rejected by a person' in agent.contexts[-1].summary


@pytest.mark.parametrize(("point", "extra"), [("compaction_made", 1), ("compaction_saved", 0)])
async def test_crash_during_compaction(store, run_agent, toolbox_db, point, extra):
    agent = Recorder()
    run = await run_agent(agent, "summarize", probe=crash_at(point))
    assert run["status"] == "succeeded"
    # An unsaved summary is written again. A saved one is reused.
    assert len(agent.logs) == len(await store.compactions(run["id"])) + extra
    assert len(effects(toolbox_db)) == 5


async def test_history_only_grows_between_compactions(run_agent):
    """Providers cache by prefix, and Claude checks it, so it must not change by itself."""
    agent = Recorder(steps=16)
    await run_agent(agent, "summarize")
    compared = 0
    for before, after in zip(agent.contexts, agent.contexts[1:], strict=False):
        if before.summary == after.summary:
            assert after.transcript[0] == before.transcript[0]
            assert [s.outcome for s in after.history][: len(before.history)] == [
                s.outcome for s in before.history
            ]
            compared += 1
    assert compared >= 8


async def test_hidden_steps_and_summaries_still_count_as_spent(store, run_agent):
    agent = Recorder()
    run = await run_agent(agent, "summarize")
    assert run["result"] == 10 * 10 + 100 * len(await store.compactions(run["id"]))


async def test_big_recent_steps_do_not_cause_endless_compaction(store, run_agent):
    agent = Recorder(steps=24)
    run = await run_agent(agent, "summarize", trigger_tokens=300, keep_recent_steps=8)
    assert 1 <= len(await store.compactions(run["id"])) <= 5  # and not one for each step


async def test_failed_summary_is_retried(run_agent):
    agent = Recorder(summaries=[RuntimeError("overloaded"), "", RetryLater(0.05, "slow down")])
    assert (await run_agent(agent, "summarize"))["status"] == "succeeded"
    assert "summary" in agent.contexts[-1].summary


async def test_summary_that_always_fails_pauses_the_run(store, run_agent):
    agent = Recorder(summaries=[RuntimeError("overloaded")] * SETTINGS.max_failures)
    run = await run_agent(agent, "summarize")
    assert run["status"] == "paused"
    assert "overloaded" in run["reason"]
    assert all(not step.status.is_open for step in await store.history(run["id"]))


async def keep_a_note(request):
    return Compacted(f"{request.options['prefix']}: {len(request.entries)} steps")


async def test_custom_strategy_from_config(run_agent):
    agent = Recorder()
    options = {"prefix": "note"}
    run = await run_agent(agent, "test_compaction:keep_a_note", options=options)
    assert run["status"] == "succeeded"
    assert "note: " in agent.contexts[-1].summary


async def test_stale_worker_cannot_save_a_compaction(store):
    run_id = await store.submit("scripted", {})
    lease = await store.claim("old", ["scripted"])
    await asyncio.sleep(store.lease_seconds + 0.1)
    await store.claim("new", ["scripted"])
    with pytest.raises(LeaseLost):
        await store.save_compaction(
            lease, CompactionRecord(run_id, 1, 1, None, "drop_steps", "stale", 0)
        )
    assert await store.compactions(run_id) == []


@pytest.mark.parametrize(
    ("agent", "strategy"),
    [
        ("agent_harness.agents:ScriptedAgent", "summarize"),  # it has no model to ask
        ("agent_harness.agents:ScriptedAgent", "sumarize"),
    ],
)
def test_mistakes_in_config_stop_the_worker_at_start_up(agent, strategy):
    config = Config.model_validate(
        {
            "tool_server": {"command": "python"},
            "agents": {"a": {"factory": agent, "compaction": {"strategy": strategy}}},
        }
    )
    with pytest.raises(ValueError, match="summarize|unknown"):
        config.load_agents()


async def test_claude_gets_thinking_only_from_after_the_compaction(store, toolbox_db):
    summary = claude_answer("so far so good")
    claude = SimulatedClaude(
        *(tool_use(n, "kv_set", key="k", value=BIG) for n in range(4)),
        summary,
        tool_use(4, "kv_get", key="unset"),
        tool_use(5, "kv_get", key="unset"),
        claude_answer("done"),
    )
    rewritten = claude.handle

    def handle(request):
        if len(claude.requests) in (4, 5):
            claude.expected_history = []  # the summary request, then the shortened history
        return rewritten(request)

    claude.handle = handle
    settings = {"claude": CompactionSettings(strategy="summarize", trigger_tokens=900)}
    settings["claude"] = settings["claude"].model_copy(update={"keep_recent_steps": 2})
    async with toolbox_gateway(toolbox_db) as gateway:
        agents = {"claude": claude.agent()}
        engine = make_engine(store, gateway, agents=agents, compaction=settings)
        run = await drive(engine, await store.submit("claude", "the task"))
    assert run["status"] == "succeeded", run["reason"]
    assert claude.replies == []
    assert "tools" not in claude.requests[4]

    opening, *rest = claude.requests[-1]["messages"]
    assert opening["content"].startswith("the task")
    assert "so far so good" in opening["content"]
    kinds = [
        [block["type"] for block in message["content"]]
        for message in rest
        if message["role"] == "assistant"
    ]
    assert kinds == [["tool_use"]] * 2 + [["thinking", "tool_use"]] * 2


async def test_chat_agent_with_a_summary(store, toolbox_db, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "test-key")
    model = SimulatedModel(
        *[chat_calls(("kv_set", {"key": "k", "value": BIG}))] * 4,
        chat_answer("four writes"),
        chat_answer("done"),
    )
    settings = {"chat": CompactionSettings(strategy="summarize", trigger_tokens=900)}
    async with toolbox_gateway(toolbox_db) as gateway:
        settings["chat"] = settings["chat"].model_copy(update={"keep_recent_steps": 1})
        agents = {"chat": model.agent()}
        engine = make_engine(store, gateway, agents=agents, compaction=settings)
        run = await drive(engine, await store.submit("chat", "the task"))
    assert run["result"] == {"answer": "done", "tokens": 60}
    assert [message["role"] for message in model.requests[-1]["messages"]] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]
    assert "four writes" in model.requests[-1]["messages"][1]["content"]


def test_shipped_config_uses_compaction():
    config = Config.load("harness.yaml")
    config.load_agents()
    assert config.compaction()["gemini"].strategy == "summarize"
    assert set(POLICIES) <= set(config.tools)
