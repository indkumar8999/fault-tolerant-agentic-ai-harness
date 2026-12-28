"""The Claude agent, through the real SDK, against a simulated API. Costs nothing."""

import json

import anthropic
import httpx2
import pytest
from support import (
    SimulatedCrash,
    call,
    crash_at,
    drive,
    effects,
    make_engine,
    script,
    toolbox_gateway,
)

from agent_harness.claude import CHEAPEST_MODEL, ClaudeAgent
from agent_harness.config import Config


def reply(*content, stop_reason, tokens=10):
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": CHEAPEST_MODEL,
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": tokens, "output_tokens": 0},
    }


def tool_use(number, tool, /, **arguments):
    """A tool call as Haiku sends it: after a thinking block whose text is left out."""
    return reply(
        {"type": "thinking", "thinking": "", "signature": f"signature-{number}"},
        {"type": "tool_use", "id": f"toolu_{number}", "name": tool, "input": arguments},
        stop_reason="tool_use",
    )


def answer(text):
    return reply({"type": "text", "text": text}, stop_reason="end_turn")


def as_text(message):
    """A message for exact comparison. Only the order of a block's own fields is ignored,
    because the SDK chooses that. The order inside a tool call's input is the model's."""
    content = message["content"]
    if isinstance(content, list):
        content = [dict(sorted(block.items())) for block in content]
    return json.dumps([message["role"], content])


class SimulatedClaude:
    """Gives fixed replies in order, and rejects a history that was edited."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.expected_history = []

    def handle(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        sent = [as_text(message) for message in body["messages"]]
        assert sent[: len(self.expected_history)] == self.expected_history
        response = self.replies.pop(0)
        if isinstance(response, int):
            error = {"type": "error", "error": {"type": "test_error", "message": "injected"}}
            return httpx2.Response(response, json=error)
        if response["stop_reason"] in ("tool_use", "end_turn"):
            said = {"role": "assistant", "content": response["content"]}
            self.expected_history = [*sent, as_text(said)]
        return httpx2.Response(200, json=response)

    def agent(self, **options):
        transport = httpx2.MockTransport(self.handle)
        client = anthropic.AsyncAnthropic(
            api_key="test",
            max_retries=0,
            http_client=anthropic.DefaultAsyncHttpxClient(transport=transport),
        )
        return ClaudeAgent(client=client, **options)


@pytest.fixture
def run_claude(store, toolbox_db):
    async def run(claude, *, probe=None, **options):
        async with toolbox_gateway(toolbox_db) as gateway:
            agents = {"claude": claude.agent(**options)}
            engine = make_engine(store, gateway, agents=agents, probe=probe)
            run_id = await store.submit("claude", "Do the task.")
            try:
                return await drive(engine, run_id)
            except SimulatedCrash:
                return await drive(engine, run_id)

    return run


async def test_uses_tools_then_answers(run_claude, toolbox_db):
    claude = SimulatedClaude(
        tool_use(1, "kv_set", key="a", value="1"), tool_use(2, "kv_get", key="a"), answer("It is 1")
    )
    run = await run_claude(claude)
    assert run["status"] == "succeeded"
    assert run["result"] == {"answer": "It is 1", "tokens": 30}
    assert effects(toolbox_db) == ["a=1"]

    first, _, last = claude.requests
    assert first["model"] == "claude-haiku-5-5"
    assert first["output_config"] == {"effort": "low"}
    assert first["tool_choice"]["disable_parallel_tool_use"] is True
    result = last["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "toolu_2"
    assert json.loads(result["content"]) == {"value": "1"}
    assert last["tools"] == first["tools"]


async def test_model_never_sees_the_idempotency_key(run_claude):
    claude = SimulatedClaude(answer("done"))
    await run_claude(claude)
    tools = {tool["name"]: tool["input_schema"] for tool in claude.requests[0]["tools"]}
    assert set(tools["counter_add"]["properties"]) == {"name", "amount"}
    assert "idempotency_key" not in tools["counter_add"]["required"]
    assert set(tools["ledger_append"]["properties"]) == {"entry"}


@pytest.mark.parametrize("point", ["decision_made", "decision_saved", "tool_called"])
async def test_conversation_survives_a_crash(run_claude, toolbox_db, point):
    # The key order here is one that jsonb would change.
    step = tool_use(1, "counter_add", amount=2, name="c")
    replies = [step, tool_use(2, "kv_get", key="a"), answer("done")]
    if point == "decision_made":
        replies.insert(0, step)  # the first reply was never saved, so it is asked for again
    claude = SimulatedClaude(*replies)
    if point == "decision_made":
        original = claude.handle

        def forget_unsaved_reply(request):
            response = original(request)
            if len(claude.requests) == 1:
                claude.expected_history = []
            return response

        claude.handle = forget_unsaved_reply
    run = await run_claude(claude, probe=crash_at(point))
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["c+2"]
    assert claude.replies == []
    replayed = claude.requests[-1]["messages"][1]["content"]
    assert replayed[0] == {"type": "thinking", "thinking": "", "signature": "signature-1"}


async def test_failed_tool_is_reported_as_an_error(run_claude):
    claude = SimulatedClaude(tool_use(1, "kv_get", wrong="x"), answer("gave up"))
    run = await run_claude(claude)
    assert run["status"] == "succeeded"
    assert claude.requests[1]["messages"][-1]["content"][0]["is_error"] is True


@pytest.mark.parametrize("status", [429, 500, 529])
async def test_temporary_api_errors_are_retried(run_claude, status):
    run = await run_claude(SimulatedClaude(status, status, answer("done")))
    assert run["status"] == "succeeded"


async def test_bad_credentials_pause_and_the_run_can_continue(store, toolbox_db):
    claude = SimulatedClaude(tool_use(1, "send_message", text="hi"), 401, answer("done"))
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, agents={"claude": claude.agent()})
        run_id = await store.submit("claude", "Do the task.")
        run = await drive(engine, run_id)
        assert run["status"] == "paused"
        assert "401" in run["reason"]
        assert len(claude.requests) == 2, "a bad key must not be retried"
        await store.resolve(run_id, "retry")
        run = await drive(engine, run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]


async def test_missing_credentials_pause(store, toolbox_db, monkeypatch, tmp_path):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")  # never reach the real API
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("claude", "Do the task.")
        run = await drive(make_engine(store, gateway, agents={"claude": ClaudeAgent()}), run_id)
    assert run["status"] == "paused"
    assert "ANTHROPIC_API_KEY" in run["reason"]


async def test_cut_off_tool_call_is_never_run(run_claude, toolbox_db):
    cut_off = {**tool_use(1, "send_message", text="hal"), "stop_reason": "max_tokens"}
    claude = SimulatedClaude(cut_off, tool_use(2, "send_message", text="whole"), answer("done"))
    run = await run_claude(claude)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["whole"]


async def test_refusal_pauses(run_claude):
    run = await run_claude(SimulatedClaude(reply(stop_reason="refusal")))
    assert run["status"] == "paused"
    assert "declined" in run["reason"]


async def test_token_limit_pauses_before_spending_more(run_claude):
    claude = SimulatedClaude(*(tool_use(n, "kv_get", key="a") for n in range(5)))
    run = await run_claude(claude, max_run_tokens=20)
    assert run["status"] == "paused"
    assert "20 tokens" in run["reason"]
    assert len(claude.requests) == 2


async def test_unreachable_tool_server_pauses_without_asking_the_model(store, toolbox_db):
    claude = SimulatedClaude()
    async with toolbox_gateway(toolbox_db) as gateway:

        async def unreachable():
            raise ConnectionError("injected")

        gateway.list_tools = unreachable
        run_id = await store.submit("claude", "Do the task.")
        run = await drive(make_engine(store, gateway, agents={"claude": claude.agent()}), run_id)
    assert run["status"] == "paused"
    assert "tool server" in run["reason"]
    assert claude.requests == []


async def test_scripted_and_claude_runs_share_a_worker(store, toolbox_db):
    config = Config.load("harness.yaml")
    assert set(config.load_agents()) == {"scripted", "claude", "gemini"}
    claude = SimulatedClaude(answer("done"))
    async with toolbox_gateway(toolbox_db) as gateway:
        agents = {**config.load_agents(), "claude": claude.agent()}
        engine = make_engine(store, gateway, agents=agents)
        scripted = await store.submit("scripted", script(call("kv_get", key="a")))
        asked = await store.submit("claude", {"goal": "anything"})
        assert (await drive(engine, scripted))["status"] == "succeeded"
        assert (await drive(engine, asked))["status"] == "succeeded"
