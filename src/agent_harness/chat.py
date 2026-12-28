"""An agent for any model behind an OpenAI-style chat API, such as Gemini or a local Ollama.

Like the Claude agent, it rebuilds every request from the saved history.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx2

from .agents import NOT_RETRYABLE, SYSTEM_PROMPT, as_text, check_budget
from .models import (
    Finish,
    Message,
    NeedsHuman,
    RetryLater,
    RunContext,
    StepStatus,
    ToolCall,
    ToolSpec,
)

DAILY_QUOTA_RETRY_SECONDS = 3600
DEFAULT_RETRY_SECONDS = 30  # Gemini sometimes sends a 429 without saying how long to wait


class ChatAgent:
    """The run's input is the task: a string, or any JSON value.

    `api_key_env` names the variable that holds the key; leave it out for a local model.
    `extra` is added to each request, for settings only some providers have.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key_env: str | None = None,
        max_tokens: int = 8_000,
        max_run_tokens: int = 100_000,
        system: str = SYSTEM_PROMPT,
        extra: dict[str, Any] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key_env = api_key_env
        self._system = system
        self._max_run_tokens = max_run_tokens
        self._settings = {"model": model, "max_tokens": max_tokens, **(extra or {})}
        self._transport = transport

    async def next_step(self, context: RunContext) -> ToolCall | Finish:
        check_budget(context, self._max_run_tokens)
        message, tokens = await self._ask(self._messages(context), context.tools)
        if calls := message.get("tool_calls"):
            # Not every provider can turn parallel calls off. Keep the first: the others were
            # never run, and the model can ask for them again once it sees this result.
            first = calls[0]
            arguments = json.loads(first["function"]["arguments"] or "{}")
            # Saved whole, because providers add fields that they need back, unchanged.
            state = {"message": {**message, "tool_calls": [first]}}
            return ToolCall(first["function"]["name"], arguments, state, tokens)
        if not message.get("content"):
            raise RuntimeError("the model gave an empty reply")
        result = {"answer": message["content"], "tokens": context.tokens_used + tokens}
        return Finish(result, {"message": message}, tokens)

    async def complete(self, system: str, text: str) -> tuple[str, int]:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": text}]
        message, tokens = await self._ask(messages, ())
        return message.get("content") or "", tokens

    async def _ask(
        self, messages: list[dict[str, Any]], tools: tuple[ToolSpec, ...]
    ) -> tuple[dict[str, Any], int]:
        """Send one request. Returns a complete reply and the tokens used."""
        headers = {}
        if self._api_key_env:
            key = os.environ.get(self._api_key_env)
            if not key:
                raise NeedsHuman(f"set {self._api_key_env} for the worker and restart it")
            headers["Authorization"] = f"Bearer {key}"
        request = {**self._settings, "messages": messages}
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in tools
            ]
        async with httpx2.AsyncClient(timeout=100, transport=self._transport) as client:
            response = await client.post(self._url, headers=headers, json=request)
        if response.status_code == 429:
            raise _rate_limit(response)
        if response.status_code in NOT_RETRYABLE:
            raise NeedsHuman(f"model API error {response.status_code}: {response.text[:500]}")
        response.raise_for_status()
        body = response.json()
        choice = body["choices"][0]
        reason = choice.get("finish_reason")
        if reason == "content_filter":
            raise NeedsHuman("the model declined to continue this task")
        if reason not in ("stop", "tool_calls"):
            # For example "length". The reply is incomplete, so don't use any of it.
            raise RuntimeError(f"the model stopped early: {reason}")
        return choice["message"], (body.get("usage") or {}).get("total_tokens", 0)

    def _messages(self, context: RunContext) -> list[dict[str, Any]]:
        """Rebuild the conversation. Earlier messages must come out identical every time."""
        messages = [{"role": "system", "content": self._system}]
        for step in context.transcript:
            if isinstance(step, Message):
                if step.role == "user":
                    messages.append({"role": "user", "content": step.text})
                elif step.agent_state:
                    messages.append(step.agent_state["message"])
                else:
                    messages.append({"role": "assistant", "content": step.text})
                continue
            said = step.agent_state["message"]
            failed = step.status is not StepStatus.SUCCEEDED
            result = {
                "role": "tool",
                "tool_call_id": said["tool_calls"][0]["id"],
                "content": as_text({"error": step.outcome} if failed else step.outcome),
            }
            messages += [said, result]
        return messages


def _rate_limit(response: httpx2.Response) -> RetryLater:
    """How long to wait, from the standard header or from the details Google sends."""
    text = response.text
    quotas = ", ".join(sorted(set(re.findall(r'"quotaId":\s*"([^"]+)"', text))))
    reason = "model API rate limit" + (f" ({quotas})" if quotas else "")
    if "PerDay" in quotas:
        return RetryLater(DAILY_QUOTA_RETRY_SECONDS, reason)
    header = re.fullmatch(r"\d+", response.headers.get("retry-after", ""))
    detail = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', text)
    if header or detail:
        return RetryLater(float(header[0] if header else detail[1]) + 1, reason)
    return RetryLater(DEFAULT_RETRY_SECONDS, reason)
