"""A real worker process that kills or freezes itself at a chosen point.

Usage: python crash_worker.py DSN TOOLBOX_DB POINT {kill,freeze}
"""

import asyncio
import os
import signal
import sys
from pathlib import Path

from mcp import StdioServerParameters
from support import LEASE_SECONDS, POLICIES, effects, make_engine

from agent_harness.gateway import McpGateway
from agent_harness.policy import ToolPolicy
from agent_harness.store import Store
from agent_harness.worker import Worker


async def main(dsn, toolbox_db, point, mode):
    path = Path(toolbox_db)
    stop_signal = {"kill": signal.SIGKILL, "freeze": signal.SIGSTOP}[mode]
    fired = False

    def fire():
        nonlocal fired
        if not fired:
            fired = True
            os.kill(os.getpid(), stop_signal)

    async def probe(name):
        if name == point:
            fire()

    class DiesDuringCall(McpGateway):
        """Dies after the tool has acted, while its response is still held back."""

        async def call(self, tool, arguments, key, policy, before_send):
            if point != "during_call":
                return await super().call(tool, arguments, key, policy, before_send)
            await self._connect()
            pending = asyncio.create_task(super().call(tool, arguments, key, policy, before_send))
            await asyncio.sleep(0.3)
            while tool != "kv_get" and not effects(path):
                await asyncio.sleep(0.01)
            assert not pending.done(), "the response arrived before the crash"
            fire()

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agent_harness.toolbox"],
        env={
            **os.environ,
            "TOOLBOX_DB": toolbox_db,
            "TOOLBOX_DELAY_AFTER_EFFECT": "3" if point == "during_call" else "0",
        },
    )
    patient = {
        name: policy.model_copy(update={"timeout_seconds": 20}) for name, policy in POLICIES.items()
    }
    patient["send_message"] = ToolPolicy(timeout_seconds=20)
    async with Store(dsn, lease_seconds=LEASE_SECONDS) as store, DiesDuringCall(server) as gateway:
        engine = make_engine(store, gateway, policies=patient, probe=probe)
        await Worker(engine, concurrency=1, poll_seconds=0.05).run_forever()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
