"""An agent that asks Claude for each next step.

It keeps nothing in memory between steps. Every request is rebuilt from the saved history, so
any worker can continue a run after a crash. Install it with: pip install 'agent-harness[claude]'
"""

from __future__ import annotations

import json
from typing import Any

import anthropic

from .models import Finish, NeedsHuman, RunContext, StepStatus, ToolCall

CHEAPEST_MODEL = "claude-haiku-5-5"

SYSTEM_PROMPT = """\
You complete tasks by calling tools, one at a time.

Tool results come from a runtime that recovers from failures. If a result says an earlier \
attempt may have worked, check before repeating the action. If a tool fails, try another way or \
explain what is blocking you. When the task is done, reply with a short final answer."""

# Sending the same request again would get the same answer.
_NOT_RETRYABLE = (400, 401, 402, 403, 404, 413, 422)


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
            "system": system,
            "output_config": {"effort": effort},
            # Each step resends the conversation, and cached input costs a tenth as much.
            "cache_control": {"type": "ephemeral"},
            # The runtime saves and recovers one tool call per step.
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        }

    async def next_step(self, context: RunContext) -> ToolCall | Finish:
        used = sum(step.agent_state["tokens"] for step in context.history)
        if used >= self._max_run_tokens:
            raise NeedsHuman(
                f"used {used} tokens, over the limit of {self._max_run_tokens} for one run"
            )
        response = await self._ask(context)
        tokens = _total_tokens(response.usage)

        match response.stop_reason:
            case "tool_use":
                calls = [block for block in response.content if block.type == "tool_use"]
                if len(calls) != 1:
                    raise RuntimeError(f"expected one tool call, got {len(calls)}")
                # Claude must get its reply back unchanged, including any thinking blocks.
                state = {"content": response.to_dict(mode="json")["content"], "tokens": tokens}
                return ToolCall(calls[0].name, calls[0].input, state)
            case "end_turn":
                answer = "".join(block.text for block in response.content if block.type == "text")
                return Finish({"answer": answer, "tokens": used + tokens})
            case "refusal":
                raise NeedsHuman("Claude declined to continue this task")
            case "model_context_window_exceeded":
                raise NeedsHuman("the conversation no longer fits in the model's context window")
            case reason:
                # For example "max_tokens". The reply is incomplete, so don't run any of it.
                raise RuntimeError(f"Claude stopped early: {reason}")

    async def _ask(self, context: RunContext) -> anthropic.types.Message:
        if self._client is None:
            # The SDK finds credentials in the environment or in an `ant auth login` profile.
            client = anthropic.AsyncAnthropic(timeout=60)
            if not (client.api_key or client.auth_token or client.credentials):
                raise NeedsHuman(
                    "no Claude credentials: set ANTHROPIC_API_KEY for the worker and restart it"
                )
            self._client = client
        try:
            return await self._client.messages.create(
                **self._settings,
                tools=[
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.input_schema,
                    }
                    for tool in context.tools
                ],
                messages=_messages(context),
            )
        except anthropic.CredentialsError as error:
            raise NeedsHuman(f"Claude credentials don't work: {error}") from error
        except anthropic.APIStatusError as error:
            if error.status_code in _NOT_RETRYABLE:
                raise NeedsHuman(
                    f"Claude API error {error.status_code}: {error.message}"
                ) from error
            raise


def _messages(context: RunContext) -> list[dict[str, Any]]:
    """Rebuild the conversation. Earlier messages must come out identical every time."""
    task = context.input if isinstance(context.input, str) else _dump(context.input)
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    for step in context.history:
        content = step.agent_state["content"]
        call_id = next(block["id"] for block in content if block["type"] == "tool_use")
        result = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": _dump(step.outcome),
            "is_error": step.status is StepStatus.FAILED,
        }
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": [result]})
    return messages


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _total_tokens(usage: anthropic.types.Usage) -> int:
    return (
        usage.input_tokens
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
        + usage.output_tokens
    )
