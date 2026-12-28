"""A person must say yes before some calls are sent, whatever else goes wrong."""

import asyncio

import psycopg
import pytest
from support import (
    POLICIES,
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

from agent_harness.config import Config
from agent_harness.models import LeaseLost, ToolCall
from agent_harness.policy import ToolPolicy
from agent_harness.store import InvalidRunState, NotFound

GUARDED = {**POLICIES, "send_message": ToolPolicy(requires_approval=True, timeout_seconds=1)}
MESSAGE = call("send_message", text="hi")


async def drive_through_crash(engine, run_id):
    try:
        return await drive(engine, run_id)
    except SimulatedCrash:
        return await drive(engine, run_id)


async def test_approved_call_is_sent_once(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=GUARDED)
        run_id = await store.submit("scripted", script(MESSAGE, call("kv_get", key="a")))
        run = await drive(engine, run_id)
        assert run["status"] == "paused"
        assert "needs approval" in run["reason"]
        assert effects(toolbox_db) == []
        assert await store.attempts(run_id) == []

        (approval,) = await store.pending_approvals()
        assert (approval["tool"], approval["arguments"]) == ("send_message", {"text": "hi"})
        await store.decide_approval(approval["id"], approve=True)
        run = await drive(engine, run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]
    assert await store.pending_approvals() == []


async def test_rejected_call_is_never_sent_and_the_agent_hears_why(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=GUARDED)
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(engine, run_id)
        (approval,) = await store.pending_approvals()
        await store.decide_approval(approval["id"], approve=False, note="too early")
        run = await drive(engine, run_id)
    assert run["status"] == "succeeded"
    assert run["result"] == [{"rejected_by": "human", "note": "too early"}]
    assert effects(toolbox_db) == []


async def test_approval_covers_one_call_only(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=GUARDED)
        run_id = await store.submit("scripted", script(MESSAGE, MESSAGE))
        await drive(engine, run_id)
        (first,) = await store.pending_approvals()
        await store.decide_approval(first["id"], approve=True)
        run = await drive(engine, run_id)
        assert run["status"] == "paused"
        assert effects(toolbox_db) == ["hi"]
        (second,) = await store.pending_approvals()
        assert second["id"] != first["id"]


@pytest.mark.parametrize("point", ["decision_saved", "approval_requested"])
async def test_crash_while_asking(store, toolbox_db, point):
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=GUARDED, probe=crash_at(point))
        run_id = await store.submit("scripted", script(MESSAGE))
        run = await drive_through_crash(engine, run_id)
        assert run["status"] == "paused"
        assert len(await store.pending_approvals()) == 1
        assert effects(toolbox_db) == []


async def test_approval_does_not_allow_a_blind_retry(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as inner:
        gateway = FaultyGateway(inner, fault_sequence("lost_response"))
        engine = make_engine(store, gateway, policies=GUARDED)
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(engine, run_id)
        (approval,) = await store.pending_approvals()
        await store.decide_approval(approval["id"], approve=True)
        run = await drive(engine, run_id)
    assert run["status"] == "paused"
    assert "may or may not" in run["reason"]
    assert effects(toolbox_db) == ["hi"]


async def test_approval_survives_a_crash_before_sending(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(make_engine(store, gateway, policies=GUARDED), run_id)
        (approval,) = await store.pending_approvals()
        await store.decide_approval(approval["id"], approve=True)
        engine = make_engine(store, gateway, policies=GUARDED, probe=crash_at("claimed"))
        run = await drive_through_crash(engine, run_id)
    assert run["status"] == "succeeded"
    assert effects(toolbox_db) == ["hi"]


@pytest.mark.parametrize("action", ["retry", "succeeded", "failed"])
async def test_resolve_cannot_bypass_approval(store, toolbox_db, action):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(make_engine(store, gateway, policies=GUARDED), run_id)
        with pytest.raises(InvalidRunState, match="approved"):
            await store.resolve(run_id, action)
    assert effects(toolbox_db) == []


async def test_answers_given_at_the_same_moment(store, dsn, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(make_engine(store, gateway, policies=GUARDED), run_id)
    (approval,) = await store.pending_approvals()
    async with await psycopg.AsyncConnection.connect(dsn) as blocker:
        # Hold the run's row so that both answers are in progress before either can finish.
        await blocker.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,))
        answers = [
            asyncio.create_task(store.decide_approval(approval["id"], approve=approve))
            for approve in (True, False)
        ]
        await asyncio.sleep(0.5)
        assert not any(answer.done() for answer in answers)
        await blocker.commit()
        results = await asyncio.gather(*answers, return_exceptions=True)
    assert sum(result == run_id for result in results) == 1
    assert sum(isinstance(result, InvalidRunState) for result in results) == 1


async def test_restarted_run_asks_again_instead_of_sending(store, dsn, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        engine = make_engine(store, gateway, policies=GUARDED)
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(engine, run_id)
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            await conn.execute("UPDATE runs SET status = 'queued' WHERE id = %s", (run_id,))
        assert (await drive(engine, run_id))["status"] == "paused"
    assert effects(toolbox_db) == []
    assert len(await store.pending_approvals()) == 1


async def test_cancelled_run_cannot_be_approved(store, toolbox_db):
    async with toolbox_gateway(toolbox_db) as gateway:
        run_id = await store.submit("scripted", script(MESSAGE))
        await drive(make_engine(store, gateway, policies=GUARDED), run_id)
        (approval,) = await store.pending_approvals()
        await store.cancel(run_id)
        assert await store.pending_approvals() == []
        with pytest.raises(InvalidRunState):
            await store.decide_approval(approval["id"], approve=True)
    assert (await store.get_run(run_id))["status"] == "cancelled"


async def test_unknown_approval(store):
    with pytest.raises(NotFound):
        await store.decide_approval("00000000-0000-0000-0000-000000000000", approve=True)


async def test_stale_worker_cannot_ask(store):
    await store.submit("scripted", {})
    lease = await store.claim("old", ["scripted"])
    await store.save_decision(lease, 0, ToolCall("send_message"))
    await asyncio.sleep(store.lease_seconds + 0.1)
    await store.claim("new", ["scripted"])
    with pytest.raises(LeaseLost):
        await store.request_approval(lease, 0, "stale")
    assert await store.pending_approvals() == []


def test_configured_workers_ask_about_unlisted_tools():
    config = Config.load("harness.yaml")
    assert config.unlisted_tools.requires_approval
    assert config.unlisted_tools.recovery == "unsafe"
    assert config.tools["send_message"].requires_approval


def test_tool_server_does_not_get_the_worker_secrets(monkeypatch):
    monkeypatch.setenv("HARNESS_API_TOKEN", "secret")
    target = Config.load("harness.yaml").tool_server.target()
    assert target.env == {"TOOLBOX_DB": "toolbox.db"}
