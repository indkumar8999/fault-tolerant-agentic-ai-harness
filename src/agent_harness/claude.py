"""An agent that asks Claude for each next step.

It keeps nothing in memory between steps. Every request is rebuilt from the saved history, so
any worker can continue a run after a crash. Install it with: pip install 'agent-harness[claude]'
"""

from __future__ import annotations

from typing import Any

import anthropic

from .agents import NOT_RETRYABLE, SYSTEM_PROMPT, as_text, check_budget
from .models import Finish, Message, NeedsHuman, RetryLater, RunContext, StepStatus, ToolCall

CHEAPEST_MODEL = "claude-haiku-5-5"


class ClaudeAgent:
    """The run's input is the task: a string, or any JSON value.

    `max_run_tokens` pauses a run before its next model call once the saved steps have used that
    many tokens. Calls whose answer was never saved, for example in a crash, are not counted.
    """

    def __init__(
        self,
        *,
        model: str = CHEAPEST_MODEL,
        effort: str = "low",
        max_tokens: int = 16_000,
        max_run_tokens: int = 300_000,
        system: str = SYSTEM_PROMPT,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self._client = client
        self._max_run_tokens = max_run_tokens
        self._settings = {
            "model": model,
            "max_tokens": max_tokens,
            "output_config": {"effort": effort},
        }
        self._system = system

    async def next_step(self, context: RunContext) -> ToolCall | Finish:
        check_budget(context, self._max_run_tokens)
        response = await self._ask(
            system=self._system,
            messages=_messages(context),
            # Each step resends the conversation, and cached input costs a tenth as much.
            cache_control={"type": "ephemeral"},
            # The runtime saves and recovers one tool call per step.
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            tools=[
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                }
                for tool in context.tools
            ],
        )
        tokens = _total_tokens(response.usage)

        match response.stop_reason:
            case "tool_use":
                calls = [block for block in response.content if block.type == "tool_use"]
                if len(calls) != 1:
                    raise RuntimeError(f"expected one tool call, got {len(calls)}")
                # Claude must get its reply back unchanged, including any thinking blocks.
                state = {"content": response.to_dict(mode="json")["content"]}
                return ToolCall(calls[0].name, calls[0].input, state, tokens)
            case "end_turn":
                state = {"content": response.to_dict(mode="json")["content"]}
                result = {"answer": _text(response), "tokens": context.tokens_used + tokens}
                return Finish(result, state, tokens)
            case reason:
                raise _stopped(reason)

    async def complete(self, system: str, text: str) -> tuple[str, int]:
        response = await self._ask(system=system, messages=[{"role": "user", "content": text}])
        if response.stop_reason != "end_turn":
            raise _stopped(response.stop_reason)
        return _text(response), _total_tokens(response.usage)

    async def _ask(self, **request: Any) -> anthropic.types.Message:
        if self._client is None:
            # The SDK finds credentials in the environment or in an `ant auth login` profile.
            client = anthropic.AsyncAnthropic(timeout=60)
            if not (client.api_key or client.auth_token or client.credentials):
                raise NeedsHuman(
                    "no Claude credentials: set ANTHROPIC_API_KEY for the worker and restart it"
                )
            self._client = client
        try:
            return await self._client.messages.create(**self._settings, **request)
        except anthropic.CredentialsError as error:
            raise NeedsHuman(f"Claude credentials don't work: {error}") from error
        except anthropic.APIStatusError as error:
            if error.status_code in NOT_RETRYABLE:
                raise NeedsHuman(
                    f"Claude API error {error.status_code}: {error.message}"
                ) from error
            wait = error.response.headers.get("retry-after", "")
            if error.status_code == 429 and wait.isdecimal():
                raise RetryLater(int(wait), "Claude API rate limit") from error
            raise


def _messages(context: RunContext) -> list[dict[str, Any]]:
    """Rebuild the conversation. Earlier messages must come out identical every time."""
    messages: list[dict[str, Any]] = []
    for step in context.transcript:
        if isinstance(step, Message) and (step.role == "user" or not step.agent_state):
            role = "user" if step.role == "user" else "assistant"
            messages.append({"role": role, "content": step.text})
            continue
        content = step.agent_state["content"]
        if step.history_changed:
            # Claude accepts a thinking block only after the exact history it was written for.
            content = [block for block in content if "thinking" not in block["type"]]
        if isinstance(step, Message):
            messages.append({"role": "assistant", "content": content or step.text})
            continue
        call_id = next(block["id"] for block in content if block["type"] == "tool_use")
        result = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": as_text(step.outcome),
            "is_error": step.status is not StepStatus.SUCCEEDED,
        }
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": [result]})
    return messages


def _text(response: anthropic.types.Message) -> str:
    return "".join(block.text for block in response.content if block.type == "text")


def _stopped(reason: str | None) -> Exception:
    if reason == "refusal":
        return NeedsHuman("Claude declined to continue this task")
    if reason == "model_context_window_exceeded":
        return NeedsHuman("the conversation no longer fits in the model's context window")
    # For example "max_tokens". The reply is incomplete, so don't use any of it.
    return RuntimeError(f"Claude stopped early: {reason}")


def _total_tokens(usage: anthropic.types.Usage) -> int:
    return (
        usage.input_tokens
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
        + usage.output_tokens
    )
