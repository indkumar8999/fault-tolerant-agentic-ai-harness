"""Many runs, several workers and random faults. The seed in a failing test's name replays
the same faults, though the operating system may still order the workers differently."""

import asyncio
import random

import pytest
from support import (
    STOPPED,
    FaultyGateway,
    SimulatedCrash,
    call,
    effects,
    make_engine,
    script,
    toolbox_gateway,
)

from agent_harness.worker import Worker

FAULTS = ["lost_request", "lost_response", "not_sent", "tool_error", "late"]


def random_step(rng, name):
    return rng.choice(
        [
            call("kv_get", key="a"),
            call("counter_add", name=name, amount=1),
            call("ledger_append", entry=name),
            call("send_message", text=name),
        ]
    )


@pytest.mark.parametrize("seed", range(20))
async def test_random_faults(store, toolbox_db, seed):
    rng = random.Random(seed)

    async def probe(_):
        if rng.random() < 0.04:
            raise SimulatedCrash

    async def worker_that_restarts(engine):
        while True:
            try:
                if not await Worker(engine).run_once():
                    await asyncio.sleep(0.02)
            except SimulatedCrash:
                pass

    scripts = {}
    for number in range(6):
        steps = script(*(random_step(rng, f"r{number}s{i}") for i in range(4)))
        scripts[await store.submit("scripted", steps)] = steps["script"]

    store.lease_seconds = 0.3
    async with toolbox_gateway(toolbox_db) as inner:
        gateway = FaultyGateway(
            inner, lambda _: rng.choice(FAULTS) if rng.random() < 0.25 else None
        )
        engine = make_engine(store, gateway, probe=probe)
        workers = [asyncio.create_task(worker_that_restarts(engine)) for _ in range(3)]
        try:
            async with asyncio.timeout(60):
                while True:
                    runs = [await store.get_run(run_id) for run_id in scripts]
                    if all(run["status"] in STOPPED for run in runs):
                        break
                    await asyncio.sleep(0.05)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        await asyncio.gather(*gateway.late)

    done = effects(toolbox_db)
    for run in runs:
        assert run["status"] in ("succeeded", "paused"), run["reason"]
        assert run["status"] == "succeeded" or run["reason"]
        steps = await store.history(run["id"])
        planned = scripts[run["id"]]
        assert [(s.tool, s.arguments) for s in steps] == [
            (p["tool"], p["arguments"]) for p in planned[: len(steps)]
        ]
        if run["status"] == "succeeded":
            assert len(steps) == len(planned)
            assert not any(step.status.is_open for step in steps)
        for step in steps:
            if step.tool == "kv_get":
                continue
            (name,) = (v for v in step.arguments.values() if isinstance(v, str))
            count = sum(name in detail.split("+") for detail in done)
            assert count <= 1, f"duplicate effect: {name}"
            if step.status == "succeeded":
                assert count == 1, f"lost effect: {name}"
