"""Built-in agents."""

from __future__ import annotations

from .models import Finish, RunContext, ToolCall


class ScriptedAgent:
    """Follows the list of calls in the run's input. Free and repeatable, so tests use it.

    Input: {"script": [{"tool": "kv_get", "arguments": {"key": "a"}}, ...]}
    """

    async def next_step(self, context: RunContext) -> ToolCall | Finish:
        script = context.input["script"]
        position = len(context.history)
        if position < len(script):
            return ToolCall(script[position]["tool"], script[position].get("arguments", {}))
        return Finish([step.outcome for step in context.history])
