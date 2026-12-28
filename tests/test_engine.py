"""Failures of tools, models and the database, with everything in one process."""

import asyncio
import time
from uuid import uuid4

import psycopg
import pytest
from support import (
    POLICIES,
    SETTINGS,
    FaultyGateway,
    SimulatedCrash,
    call,
    crash_at,
    drive,
    effects,
    fault_sequence,
    make_engine,
    script,
    toolbox_gateway,
)

from agent_harness.models import Finish, RetryLater, ToolCall
from agent_harness.worker import Worker

LEDGER = call("ledger_append", entry="e")
MESSAGE = call("send_message", text="hi")
COUNTER = call("counter_add", name="c", amount=5)


async def test_a_run_without_faults(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit(
            "scripted", script(call("kv_set", key="a", value="1"), call("kv_get", key="a"), COUNTER)
        )
        run = await drive(make_engine(store, gateway), run_id)
    assert run["status"] == "succeeded"
    assert run["result"] == [{"ok": True}, {"value": "1"}, {"total": 5}]


@pytest.mark.parametrize("fault", ["lost_response", "lost_request", "not_sent", "late"])
@pytest.mark.parametrize("step", [COUNTER, LEDGER], ids=["idempotent", "checkable"])
async def test_recoverable_tools_take_effect_once(store, toolbox_db, step, fault):
    async with toolbox_gateway(toolbox_db) as inner:
        gateway = FaultyGateway(inner, fault_sequence(fault))
        run_id = await store.submit("scripted", script(step))
        run = await drive(make_engine(store, gateway), run_id)
        await asyncio.gather(*gateway.late)
    assert run["status"] == "succeeded"
    assert len(effects(toolbox_db)) == 1


@pytest.mark.parametrize(("fault", "sent"), [("lost_response", 1), ("lost_request", 0)])
async def test_unsafe_tool_pauses_when_the_outcome_is_unclear(store, toolbox_db, fault, sent):
    async with toolbox_gateway(toolbox_db) as inner:
        engine = make_engine(store, FaultyGateway(inner, fault_sequence(fault)))
        run_id = await store.submit("scripted", script(MESSAGE))
        run = await drive(engine, run_id)
        assert run["status"] == "paused"
        assert "send_message" in run["reason"]
        assert len(effects(toolbox_db)) == sent

        if sent:
            await store.resolve(run_id, "succeeded", {"sent": "hi"})
        else:
            await store.resolve(run_id, "retry")
        run = await drive(engine, run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]


async def test_unsafe_tool_is_retried_when_it_was_never_sent(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as inner:
        gateway = FaultyGateway(inner, fault_sequence("not_sent", "not_sent"))
        run_id = await store.submit("scripted", script(MESSAGE))
        run = await drive(make_engine(store, gateway), run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]


async def test_unsent_retry_does_not_hide_an_earlier_unclear_attempt(store, toolbox_db):
    faults = fault_sequence("lost_response", "not_sent", "not_sent", "not_sent")
    async with toolbox_gateway(toolbox_db) as inner:
        run_id = await store.submit("scripted", script(COUNTER))
        run = await drive(make_engine(store, FaultyGateway(inner, faults)), run_id)
    assert run["status"] == "paused"  # and not "failed: never sent", which would be false


async def test_tool_errors_go_back_to_the_agent(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit(
            "scripted", script(call("no_such_tool"), call("kv_get", wrong="x"), MESSAGE)
        )
        run = await drive(make_engine(store, gateway), run_id)
        steps = await store.history(run_id)
    assert run["status"] == "succeeded"
    assert [step.status for step in steps] == ["failed", "failed", "succeeded"]


async def test_a_real_timeout_after_the_tool_acted(store, toolbox_db):
    impatient = {
        "ledger_append": POLICIES["ledger_append"].model_copy(update={"timeout_seconds": 0.2})
    }
    async with toolbox_gateway(toolbox_db, delay_after_effect=0.6) as gateway:
        run_id = await store.submit("scripted", script(LEDGER))
        run = await drive(make_engine(store, gateway, policies=impatient), run_id)
        attempts = await store.attempts(run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["e"]
    assert [attempt["status"] for attempt in attempts] == ["unknown"]


async def test_saved_decision_is_reused_after_a_crash(store, toolbox_db):
    class Fickle:
        """Never gives the same answer twice, like a real model."""

        calls = 0

        async def next_step(self, context):
            self.calls += 1
            if context.history:
                return Finish()
            return ToolCall("send_message", {"text": uuid4().hex})

    agent = Fickle()
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(
            store, gateway, agents={"fickle": agent}, probe=crash_at("decision_saved")
        )
        run_id = await store.submit("fickle", None)
        with pytest.raises(SimulatedCrash):
            await Worker(engine).run_once()
        (saved,) = await store.history(run_id)
        run = await drive(engine, run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == [saved.arguments["text"]]
    assert agent.calls == 2


class Flaky:
    def __init__(self, *answers):
        self.answers = list(answers)

    async def next_step(self, context):
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if answer == "hang":
            await asyncio.sleep(60)
        return answer


async def test_agent_failures_are_retried(store, toolbox_db):
    agent = Flaky(RuntimeError("rate limited"), "hang", "nonsense", Finish("ok"))
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("flaky", None)
        run = await drive(make_engine(store, gateway, agents={"flaky": agent}), run_id)
    assert (run["status"], run["result"]) == ("succeeded", "ok")


async def test_agent_that_always_fails_pauses_the_run(store, toolbox_db):
    agent = Flaky(RuntimeError("bad key"))
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("flaky", None)
        run = await drive(make_engine(store, gateway, agents={"flaky": agent}), run_id)
    assert run["status"] == "paused"
    assert "bad key" in run["reason"]
    assert run["failures"] == SETTINGS.max_failures - 1


async def test_rate_limits_wait_without_counting_as_failures(store, toolbox_db):
    waits = [RetryLater(0.05, "slow down")] * (SETTINGS.max_failures + 2)
    agent = Flaky(*waits, Finish("ok"))
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("flaky", None)
        run = await drive(make_engine(store, gateway, agents={"flaky": agent}), run_id)
    assert (run["status"], run["failures"]) == ("succeeded", 0)


async def test_endless_agent_loop_hits_the_step_limit(store, toolbox_db):
    agent = Flaky(ToolCall("kv_get", {"key": "a"}))
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("flaky", None, max_steps=3)
        run = await drive(make_engine(store, gateway, agents={"flaky": agent}), run_id)
    assert run["status"] == "failed"
    assert len(await store.history(run_id)) == 3


async def test_run_that_keeps_killing_workers_is_paused(store, toolbox_db):
    async def always_crash(name):
        if name == "before_decision":
            raise SimulatedCrash

    store.lease_seconds = 0.05
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, probe=always_crash)
        run_id = await store.submit("scripted", script())
        for _ in range(SETTINGS.max_crashes + 1):
            with pytest.raises(SimulatedCrash):
                await Worker(engine).run_once()
            await asyncio.sleep(0.1)
        await Worker(engine).run_once()
    run = await store.get_run(run_id)
    assert run["status"] == "paused"
    assert "workers stopped" in run["reason"]


async def test_dropped_database_connections(store, dsn, toolbox_db):
    dropped = False

    async def drop_connections(name):
        nonlocal dropped
        if name == "tool_called" and not dropped:
            dropped = True
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
                await conn.execute(
                    """SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                       WHERE datname = current_database() AND pid <> pg_backend_pid()"""
                )

    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, probe=drop_connections)
        run_id = await store.submit("scripted", script(LEDGER, COUNTER))
        run = await drive(engine, run_id)
    assert dropped
    assert run["status"] == "succeeded"
    assert len(effects(toolbox_db)) == 2


async def test_cancel_stops_before_the_next_step(store, toolbox_db):
    async def cancel_during_first_call(name):
        if name == "tool_called":
            await store.cancel(run_id)

    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("scripted", script(COUNTER, MESSAGE))
        run = await drive(make_engine(store, gateway, probe=cancel_during_first_call), run_id)
    assert run["status"] == "cancelled"
    assert effects(toolbox_db) == ["c+5"]


async def test_worker_frozen_before_sending_does_not_send(store, toolbox_db):
    intents = 0

    async def freeze_before_second_call(name):
        nonlocal intents
        intents += name == "intent_saved"
        if name == "intent_saved" and intents == 2:
            time.sleep(store.lease_seconds + 0.2)  # noqa: ASYNC251 - blocks heartbeats too

    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, probe=freeze_before_second_call)
        # The first call opens the connection, so nothing delays the second one.
        run_id = await store.submit("scripted", script(call("kv_get", key="a"), MESSAGE))
        run = await drive(engine, run_id)
    assert run["status"] == "paused"
    assert effects(toolbox_db) == []


async def test_heartbeat_outlives_the_lease(store, toolbox_db):
    """A call longer than the lease must not lose the run while its worker is healthy."""
    policies = {"send_message": POLICIES["kv_get"].model_copy(update={"timeout_seconds": 5})}

    async def slow(name):
        if name == "intent_saved":
            await asyncio.sleep(store.lease_seconds * 1.8)

    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=policies, probe=slow)
        run_id = await store.submit("scripted", script(MESSAGE))
        run = await drive(engine, run_id)
    assert (run["status"], run["lease_token"]) == ("succeeded", 1)
