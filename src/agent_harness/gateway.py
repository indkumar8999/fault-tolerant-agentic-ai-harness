"""The only path from the runtime to tools."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from mcp import Client, ConnectionClosedError, MCPError, StdioServerParameters

from .models import CallOutcome, OutcomeKind, ToolSpec
from .policy import Check, ToolPolicy

log = logging.getLogger(__name__)

KEY_META = "agent-harness/idempotency-key"
_REJECTED = (-32601, -32602)  # method not found, invalid params


class ToolGateway(Protocol):
    async def list_tools(self) -> tuple[ToolSpec, ...]:
        """List the tools on offer. Raises if the server can't be reached."""
        ...

    async def call(
        self,
        tool: str,
        arguments: dict[str, Any],
        key: str,
        policy: ToolPolicy,
        before_send: Callable[[], None] = lambda: None,
    ) -> CallOutcome:
        """Call a tool. Reports every failure as an outcome, never as an exception.

        `before_send` runs at the last moment before the request leaves. If it raises, nothing
        is sent and the exception is passed on.
        """
        ...

    async def check(self, key: str, policy: ToolPolicy) -> tuple[Check, Any]:
        """Ask the policy's check tool what happened to an earlier call."""
        ...


@dataclass
class _Connection:
    client: Client
    tools: dict[str, ToolSpec]
    stop: asyncio.Event


class McpGateway:
    """Talks to one MCP server, and reconnects if the connection breaks.

    `server` is anything mcp.Client accepts: a stdio command, a URL or an in-process server.
    """

    def __init__(self, server: StdioServerParameters | str | Any, *, connect_timeout: float = 15):
        self._server = server
        self._connect_timeout = connect_timeout
        self._lock = asyncio.Lock()
        self._current: _Connection | None = None
        self._owners: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> McpGateway:
        return self

    async def __aexit__(self, *_: object) -> None:
        self._drop(self._current)
        if self._owners:
            _, stuck = await asyncio.wait(self._owners, timeout=10)
            for task in stuck:
                task.cancel()

    async def list_tools(self) -> tuple[ToolSpec, ...]:
        connection = await self._connect()
        return tuple(spec for _, spec in sorted(connection.tools.items()))

    async def call(
        self,
        tool: str,
        arguments: dict[str, Any],
        key: str,
        policy: ToolPolicy,
        before_send: Callable[[], None] = lambda: None,
    ) -> CallOutcome:
        try:
            connection = await self._connect()
        except Exception as error:
            return CallOutcome(OutcomeKind.NOT_SENT, f"tool server unavailable: {error!r}")
        if tool not in connection.tools:
            return CallOutcome(OutcomeKind.FAILED, f"unknown tool: {tool}")
        if policy.key_argument:
            arguments = {**arguments, policy.key_argument: key}

        before_send()
        # From here on the tool may have acted, so only a clear answer counts as an outcome.
        try:
            async with asyncio.timeout(policy.timeout_seconds):
                result = await connection.client.call_tool(tool, arguments, meta={KEY_META: key})
        except TimeoutError:
            return CallOutcome(OutcomeKind.UNKNOWN, "timed out")
        except MCPError as error:
            if isinstance(error, ConnectionClosedError):
                self._drop(connection)
            elif error.code in _REJECTED:
                return CallOutcome(OutcomeKind.FAILED, str(error))
            return CallOutcome(OutcomeKind.UNKNOWN, repr(error))
        except Exception as error:
            self._drop(connection)
            return CallOutcome(OutcomeKind.UNKNOWN, repr(error))

        value = result.structured_content
        if value is None:
            value = [block.model_dump(mode="json", exclude_none=True) for block in result.content]
        return CallOutcome(OutcomeKind.FAILED if result.is_error else OutcomeKind.SUCCEEDED, value)

    async def check(self, key: str, policy: ToolPolicy) -> tuple[Check, Any]:
        checker = ToolPolicy(recovery="read_only", timeout_seconds=policy.timeout_seconds)
        outcome = await self.call(policy.check_tool, {policy.check_argument: key}, key, checker)
        if outcome.kind is OutcomeKind.SUCCEEDED and isinstance(outcome.value, dict):
            if outcome.value.get("status") == Check.DONE:
                return Check.DONE, outcome.value.get("result")
            if outcome.value.get("status") == Check.NOT_FOUND:
                return Check.NOT_FOUND, None
        return Check.UNCLEAR, outcome.value

    async def _connect(self) -> _Connection:
        async with self._lock:
            if self._current is None:
                ready: asyncio.Future[_Connection] = asyncio.get_running_loop().create_future()
                owner = asyncio.create_task(self._own_connection(ready))
                self._owners.add(owner)
                owner.add_done_callback(self._owners.discard)
                try:
                    async with asyncio.timeout(self._connect_timeout):
                        self._current = await ready
                except BaseException:
                    owner.cancel()
                    raise
            return self._current

    async def _own_connection(self, ready: asyncio.Future[_Connection]) -> None:
        """Hold one connection open. The SDK needs it opened and closed by the same task."""
        connection = None
        try:
            async with Client(self._server) as client:
                tools, cursor = {}, None
                while True:
                    page = await client.list_tools(cursor=cursor)
                    for tool in page.tools:
                        spec = ToolSpec(tool.name, tool.description or "", tool.input_schema)
                        tools[tool.name] = spec
                    cursor = page.next_cursor
                    if not cursor:
                        break
                connection = _Connection(client, tools, asyncio.Event())
                if not ready.done():
                    ready.set_result(connection)
                await connection.stop.wait()
        except Exception as error:
            if ready.done():
                log.warning("tool server connection ended: %r", error)
            else:
                ready.set_exception(error)
        finally:
            if self._current is connection:
                self._current = None

    def _drop(self, connection: _Connection | None) -> None:
        if connection is not None:
            connection.stop.set()
            if self._current is connection:
                self._current = None
