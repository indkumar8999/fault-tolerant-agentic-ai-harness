"""Policies, helpers and fault injectors shared by the tests."""

import asyncio
import random
import sqlite3

from agent_harness.agents import ScriptedAgent
from agent_harness.engine import Engine, EngineSettings
from agent_harness.gateway import McpGateway
from agent_harness.models import CallOutcome, OutcomeKind
from agent_harness.policy import ToolPolicy
from agent_harness.toolbox import create_server
from agent_harness.worker import Worker

LEASE_SECONDS = 1.0
STOPPED = ("succeeded", "failed", "cancelled", "paused")

POLICIES = {
    "kv_get": ToolPolicy(recovery="read_only", timeout_seconds=1),
    "kv_set": ToolPolicy(recovery="idempotent", timeout_seconds=1),
    "counter_add": ToolPolicy(
        recovery="idempotent", key_argument="idempotency_key", timeout_seconds=1
    ),
    "ledger_append": ToolPolicy(
        recovery="checkable",
        key_argument="operation_key",
        check_tool="ledger_status",
        timeout_seconds=1,
        settle_seconds=0.3,
    ),
    # send_message is left out on purpose: unlisted tools must count as unsafe.
}
SETTINGS = EngineSettings(agent_timeout_seconds=2, backoff_seconds=0.02, max_backoff_seconds=0.1)


def call(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


def script(*calls):
    return {"script": list(calls)}


def make_engine(store, gateway, **options):
    options.setdefault("agents", {"scripted": ScriptedAgent()})
    options.setdefault("settings", SETTINGS)
    return Engine(store, gateway, policies=options.pop("policies", POLICIES), **options)


def toolbox_gateway(path, **options):
    return McpGateway(create_server(path, **options))


async def drive(engine, run_id, *, timeout=20):
    """Work until the run stops, the way a pool of workers would."""
    worker = Worker(engine)
    async with asyncio.timeout(timeout):
        while (run := await engine.store.get_run(run_id))["status"] not in STOPPED:
            if not await worker.run_once():
                await asyncio.sleep(0.02)
    return run


def effects(path, tool=None):
    """What the tools really did, from the tool server's own log."""
    if not path.exists():
        return []
    conn = sqlite3.connect(path, timeout=10)
    try:
        rows = conn.execute("SELECT tool, detail FROM effects ORDER BY id").fetchall()
    except sqlite3.OperationalError:  # the server has not created its tables yet
        return []
    finally:
        conn.close()
    return [detail for name, detail in rows if tool in (None, name)]


class SimulatedCrash(BaseException):
    """Stops a worker without letting any error handler run, like a dead process."""


def crash_at(point):
    """A probe that crashes the first time it reaches a point."""
    crashed = False

    async def probe(name):
        nonlocal crashed
        if name == point and not crashed:
            crashed = True
            raise SimulatedCrash(point)

    return probe


class FaultyGateway:
    """Breaks tool calls in the ways a real network and server would.

    `choose(tool)` returns the fault for each call, or None to let it through.
    """

    def __init__(self, inner, choose):
        self.inner = inner
        self.choose = choose
        self.late = set()

    async def call(self, tool, arguments, key, policy, before_send):
        fault = self.choose(tool)
        if fault == "not_sent":
            return CallOutcome(OutcomeKind.NOT_SENT, "injected: connection refused")
        if fault == "tool_error":
            return CallOutcome(OutcomeKind.FAILED, "injected: tool error")
        if fault == "lost_request":
            return CallOutcome(OutcomeKind.UNKNOWN, "injected: request lost")
        if fault == "late":
            self.late.add(asyncio.create_task(self._call_late(tool, arguments, key, policy)))
            return CallOutcome(OutcomeKind.UNKNOWN, "injected: timed out, but lands later")
        outcome = await self.inner.call(tool, arguments, key, policy, before_send)
        if fault == "lost_response":
            return CallOutcome(OutcomeKind.UNKNOWN, "injected: response lost")
        return outcome

    async def _call_late(self, tool, arguments, key, policy):
        await asyncio.sleep(random.uniform(0.05, 0.6))
        await self.inner.call(tool, arguments, key, policy)

    async def list_tools(self):
        return await self.inner.list_tools()

    async def check(self, key, policy):
        return await self.inner.check(key, policy)


def fault_sequence(*faults):
    remaining = list(faults)
    return lambda tool: remaining.pop(0) if remaining else None
