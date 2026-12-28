"""Claims runs and keeps their leases alive while the engine works on them."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from uuid import uuid4

import psycopg
from psycopg_pool import PoolTimeout

from .engine import Engine
from .models import Lease, LeaseLost

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, engine: Engine, *, concurrency: int = 4, poll_seconds: float = 0.5) -> None:
        self.engine = engine
        self.name = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
        self._concurrency = concurrency
        self._poll_seconds = poll_seconds

    async def run_forever(self) -> None:
        async with asyncio.TaskGroup() as group:
            for _ in range(self._concurrency):
                group.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            try:
                worked = await self.run_once()
            except (psycopg.OperationalError, PoolTimeout) as error:
                # The lease will expire, and any worker can then recover the run.
                log.warning("database unavailable: %r", error)
                worked = False
            except Exception:
                log.exception("unexpected error; the run will be recovered")
                worked = False
            if not worked:
                await asyncio.sleep(self._poll_seconds)

    async def run_once(self) -> bool:
        """Claim and work on one run. Returns False if none was ready."""
        lease = await self.engine.store.claim(self.name, list(self.engine.agents))
        if lease is None:
            return False
        work = asyncio.create_task(self.engine.run(lease))
        heartbeat = asyncio.create_task(self._heartbeat(lease))
        try:
            await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                work.result()
            else:
                heartbeat.result()
        except LeaseLost as error:
            log.warning("stopped working: %s", error)
        finally:
            for task in (work, heartbeat):
                task.cancel()
            await asyncio.gather(work, heartbeat, return_exceptions=True)
        return True

    async def _heartbeat(self, lease: Lease) -> None:
        store = self.engine.store
        while True:
            await asyncio.sleep(store.lease_seconds / 3)
            try:
                async with asyncio.timeout(max(lease.deadline - time.monotonic(), 0)):
                    await store.renew(lease)
            except (psycopg.OperationalError, PoolTimeout, TimeoutError) as error:
                log.warning("could not renew the lease: %r", error)
                lease.ensure_live()
