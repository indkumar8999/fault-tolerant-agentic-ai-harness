"""The OpenAI-style chat agent against a simulated API. Costs nothing."""

import json

import httpx2
import pytest
from support import SimulatedCrash, crash_at, drive, effects, make_engine, toolbox_gateway

from agent_harness.chat import ChatAgent, _rate_limit
from agent_harness.models import RetryLater


def reply(message, finish_reason):
    message = {"role": "assistant", **message}
    choice = {"index": 0, "message": message, "finish_reason": finish_reason}
    return {"choices": [choice], "usage": {"total_tokens": 10}}


def tool_calls(*calls):
    """Calls as Gemini sends them, with a signature it must get back."""
    return reply(
        {
            "tool_calls": [
                {
                    "id": f"call-{name}-{number}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                    "extra_content": {"google": {"thought_signature": f"sig-{number}"}},
                }
                for number, (name, arguments) in enumerate(calls)
            ]
        },
        "tool_calls",
    )


def answer(text):
    return reply({"content": text}, "stop")


class SimulatedModel:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def handle(self, request):
        assert request.headers["authorization"] == "Bearer test-key"
        self.requests.append(json.loads(request.content))
        response = self.replies.pop(0)
        if isinstance(response, httpx2.Response):
            return response
        return httpx2.Response(200, json=response)

    def agent(self, **options):
        return ChatAgent(
            base_url="http://model.test/v1/",
            model="test-model",
            api_key_env="TEST_MODEL_KEY",
            transport=httpx2.MockTransport(self.handle),
            **options,
        )


@pytest.fixture
def run_model(store, toolbox_db, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "test-key")

    async def run(model, *, probe=None, **options):
        async with toolbox_gateway(toolbox_db) as gateway:
            agents = {"chat": model.agent(**options)}
            engine = make_engine(store, gateway, agents=agents, probe=probe)
            run_id = await store.submit("chat", "Do the task.")
            try:
                return await drive(engine, run_id)
            except SimulatedCrash:
                return await drive(engine, run_id)

    return run


@pytest.mark.parametrize("point", [None, "decision_saved", "tool_called"])
async def test_uses_a_tool_then_answers(run_model, toolbox_db, point):
    model = SimulatedModel(
        tool_calls(("counter_add", {"amount": 2, "name": "c"})), answer("It is 2")
    )
    run = await run_model(model, probe=crash_at(point))
    assert (run["status"], run["result"]) == ("succeeded", {"answer": "It is 2", "tokens": 20})
    assert effects(toolbox_db) == ["c+2"]
    first, second = model.requests
    assert second["messages"][:2] == first["messages"]
    said, result = second["messages"][2:]
    assert said["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-0"
    assert said["tool_calls"][0]["function"]["arguments"] == '{"amount": 2, "name": "c"}'
    assert result["tool_call_id"] == "call-counter_add-0"
    assert json.loads(result["content"]) == {"total": 2}


async def test_only_the_first_of_several_calls_runs(run_model, toolbox_db):
    model = SimulatedModel(
        tool_calls(("send_message", {"text": "one"}), ("send_message", {"text": "two"})),
        answer("done"),
    )
    await run_model(model)
    assert effects(toolbox_db) == ["one"]
    assert len(model.requests[1]["messages"][2]["tool_calls"]) == 1


@pytest.mark.parametrize(
    "bad",
    [
        reply({"content": "cut o"}, "length"),
        reply({"content": None}, "stop"),
        reply(
            {"tool_calls": [{"id": "x", "function": {"name": "kv_get", "arguments": '{"ke'}}]},
            "tool_calls",
        ),
        httpx2.Response(503, json={"error": "high demand"}),
        httpx2.Response(200, text="not json"),
    ],
    ids=["cut_off", "empty", "broken_arguments", "overloaded", "not_json"],
)
async def test_unusable_replies_are_asked_for_again(run_model, bad):
    run = await run_model(SimulatedModel(bad, answer("done")))
    assert run["status"] == "succeeded"


async def test_rejected_key_pauses(run_model):
    model = SimulatedModel(httpx2.Response(400, json={"error": "API key not valid"}))
    run = await run_model(model)
    assert run["status"] == "paused"
    assert "API key not valid" in run["reason"]
    assert "test-key" not in run["reason"]


async def test_missing_key_pauses(run_model, monkeypatch):
    model = SimulatedModel()
    monkeypatch.delenv("TEST_MODEL_KEY")
    run = await run_model(model)
    assert run["status"] == "paused"
    assert "TEST_MODEL_KEY" in run["reason"]


async def test_token_limit_pauses(run_model):
    model = SimulatedModel(*[tool_calls(("kv_get", {"key": "a"}))] * 3)
    run = await run_model(model, max_run_tokens=20)
    assert run["status"] == "paused"
    assert len(model.requests) == 2


def google_429(quota, delay):
    details = [{"violations": [{"quotaId": quota}]}, {"retryDelay": delay}]
    return httpx2.Response(429, json=[{"error": {"code": 429, "details": details}}])


@pytest.mark.parametrize(
    ("response", "seconds"),
    [
        (httpx2.Response(429, headers={"retry-after": "7"}), 8),
        (google_429("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "34.5s"), 35.5),
        (google_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "2s"), 3600),
        (httpx2.Response(429, json={"error": "Resource has been exhausted"}), 30),
    ],
    ids=["header", "per_minute", "per_day", "no_details"],
)
def test_rate_limits_say_how_long_to_wait(response, seconds):
    error = _rate_limit(response)
    assert isinstance(error, RetryLater)
    assert error.seconds == seconds
