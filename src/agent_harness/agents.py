"""The scripted agent, and what the LLM agents share."""

from __future__ import annotations

import json
from typing import Any

from .models import Finish, NeedsHuman, RunContext, ToolCall

SYSTEM_PROMPT = """\
You complete tasks by calling tools, one at a time.

Tool results come from a runtime that recovers from failures. If a result says an earlier \
attempt may have worked, check before repeating the action. If a tool fails, try another way or \
explain what is blocking you. If a person rejected a call, respect that: don't get the same effect \
some other way. When the task is done, reply with a short final answer."""

# HTTP errors where sending the same request again would get the same answer.
NOT_RETRYABLE = (400, 401, 402, 403, 404, 413, 422)


def as_text(value: Any) -> str:
    """JSON that comes out identical every time, so a rebuilt conversation never changes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def check_budget(context: RunContext, limit: int) -> None:
    """Pause the run if its saved steps have used up the limit."""
    if context.tokens_used >= limit:
        raise NeedsHuman(
            f"used {context.tokens_used} tokens, over the limit of {limit} for one run"
        )


def opening_message(context: RunContext) -> str:
    """The task, followed by the summary if older steps were compacted."""
    task = context.input if isinstance(context.input, str) else as_text(context.input)
    return f"{task}\n\n{context.summary}" if context.summary else task


class ScriptedAgent:
    """Follows the list of calls in the run's input. Free and repeatable, so tests use it.

    Input: {"script": [{"tool": "kv_get", "arguments": {"key": "a"}}, ...]}
    """

    async def next_step(self, context: RunContext) -> ToolCall | Finish:
        script = context.input["script"]
        position = context.steps_taken
        if position < len(script):
            return ToolCall(script[position]["tool"], script[position].get("arguments", {}))
        return Finish([step.outcome for step in context.history])
