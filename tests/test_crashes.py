"""Real worker processes, killed or frozen at every point where that could matter."""

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from support import call, drive, effects, make_engine, script, toolbox_gateway

POINTS = [
    "claimed",
    "before_decision",
    "decision_made",
    "decision_saved",
    "intent_saved",
    "during_call",
    "tool_called",
    "outcome_saved",
    "run_finished",
]
TOOLS = {
    "read_only": (call("kv_get", key="a"), 0),
    "naturally_idempotent": (call("kv_set", key="a", value="1"), 1),
    "idempotent_by_key": (call("counter_add", name="c", amount=1), 1),
    "checkable": (call("ledger_append", entry="e"), 1),
    "unsafe": (call("send_message", text="hi"), 1),
}


def start_worker(dsn, toolbox_db, point, mode):
    program = Path(__file__).with_name("crash_worker.py")
    return subprocess.Popen(
        [sys.executable, str(program), dsn, str(toolbox_db), point, mode],
        stderr=subprocess.PIPE,
    )


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("kind", TOOLS)
async def test_killed_worker(store, dsn, toolbox_db, kind, point):
    step, expected = TOOLS[kind]
    run_id = await store.submit("scripted", script(step))
    process = start_worker(dsn, toolbox_db, point, "kill")
    try:
        _, stderr = await asyncio.to_thread(process.communicate, timeout=20)
    finally:
        process.kill()
    assert process.returncode == -signal.SIGKILL, stderr.decode()

    async with toolbox_gateway(toolbox_db) as gateway:
        run = await drive(make_engine(store, gateway), run_id)

    count = len(effects(toolbox_db))
    if kind == "unsafe" and point in ("intent_saved", "during_call", "tool_called"):
        assert run["status"] == "paused"
        assert count == (0 if point == "intent_saved" else 1)
    elif kind == "naturally_idempotent" and point in ("during_call", "tool_called"):
        assert run["status"] == "succeeded"
        assert count == 2  # repeated on purpose: writing the same value again is harmless
    else:
        assert run["status"] == "succeeded"
        assert count == expected


@pytest.mark.parametrize("point", ["intent_saved", "tool_called"])
async def test_frozen_worker_wakes_up_after_losing_its_lease(store, dsn, toolbox_db, point):
    run_id = await store.submit("scripted", script(TOOLS["unsafe"][0]))
    process = start_worker(dsn, toolbox_db, point, "freeze")
    try:
        _, status = await asyncio.to_thread(os.waitpid, process.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status)
        already_sent = effects(toolbox_db)

        async with toolbox_gateway(toolbox_db) as gateway:
            run = await drive(make_engine(store, gateway), run_id)
        assert run["status"] == "paused"

        os.kill(process.pid, signal.SIGCONT)
        await asyncio.sleep(1)
        assert process.poll() is None, "the stale worker should survive and look for other work"
        assert effects(toolbox_db) == already_sent
        after = await store.get_run(run_id)
        assert (after["status"], after["lease_token"]) == ("paused", run["lease_token"])
    finally:
        process.kill()
        process.communicate()
