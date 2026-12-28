import asyncio

import psycopg
import pytest

from agent_harness.models import CallOutcome, LeaseLost, OutcomeKind, RunStatus, ToolCall
from agent_harness.store import InvalidRunState, RequestKeyConflict


async def test_request_key_prevents_duplicate_runs(store):
    first = await store.submit("scripted", {"a": 1}, request_key="k")
    assert await store.submit("scripted", {"a": 1}, request_key="k") == first
    with pytest.raises(RequestKeyConflict):
        await store.submit("scripted", {"a": 2}, request_key="k")


async def test_concurrent_claims_never_share_a_run(store):
    for _ in range(10):
        await store.submit("scripted", {})
    leases = await asyncio.gather(*(store.claim(f"w{i}", ["scripted"]) for i in range(20)))
    # Skipped rows can make a claim come back empty, but a run is never handed out twice.
    claimed = [lease.run_id for lease in leases if lease]
    assert claimed
    assert len(claimed) == len(set(claimed))


async def test_workers_only_claim_agents_they_have(store):
    await store.submit("other", {})
    assert await store.claim("w", ["scripted"]) is None


async def test_every_write_by_a_stale_worker_is_rejected(store):
    run_id = await store.submit("scripted", {})
    stale = await store.claim("old", ["scripted"])
    await store.save_decision(stale, 0, ToolCall("send_message", {"text": "hi"}))
    attempt = await store.begin_attempt(stale, 0)
    await asyncio.sleep(store.lease_seconds + 0.1)
    current = await store.claim("new", ["scripted"])
    assert current.token == stale.token + 1

    success = CallOutcome(OutcomeKind.SUCCEEDED, "stale")
    for write in (
        store.renew(stale),
        store.save_decision(stale, 1, ToolCall("kv_get")),
        store.begin_attempt(stale, 0),
        store.end_attempt(stale, 0, attempt, success),
        store.settle_step(stale, 0, "succeeded", "stale"),
        store.release(stale, 0, "stale"),
        store.pause(stale, "stale"),
        store.finish(stale, RunStatus.SUCCEEDED, result="stale"),
    ):
        with pytest.raises(LeaseLost):
            await write
    (step,) = await store.history(run_id)
    assert step.status == "started"
    assert len(await store.attempts(run_id)) == 1
    assert (await store.get_run(run_id))["status"] == "running"


async def test_values_postgres_rejects_are_cleaned(store):
    await store.submit("scripted", {})
    lease = await store.claim("w", ["scripted"])
    await store.save_decision(lease, 0, ToolCall("t", {"a": "x\x00y", "b": float("nan")}))
    (step,) = await store.history(lease.run_id)
    assert step.arguments == {"a": "x\ufffdy", "b": "nan"}


async def test_only_paused_runs_can_be_resolved(store):
    run_id = await store.submit("scripted", {})
    with pytest.raises(InvalidRunState):
        await store.resolve(run_id, "retry")


async def test_cancel(store):
    queued = await store.submit("scripted", {})
    assert await store.cancel(queued) == "cancelled"
    with pytest.raises(InvalidRunState):
        await store.cancel(queued)
    running = await store.submit("scripted", {})
    lease = await store.claim("w", ["scripted"])
    assert await store.cancel(running) == "running"
    assert await store.renew(lease) is True


async def test_migrate_upgrades_a_stage_1_database(store, dsn):
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute("ALTER TABLE steps DROP COLUMN agent_state")
    await store.migrate()
    await store.submit("scripted", {})
    lease = await store.claim("w", ["scripted"])
    await store.save_decision(lease, 0, ToolCall("t", {}, {"any": "state"}))
    (step,) = await store.history(lease.run_id)
    assert step.agent_state == {"any": "state"}
