"""Measures step overhead, throughput and recovery time. Uses no model, network or API quota.

Run it with: python benchmarks/bench.py [overhead] [throughput] [ceiling] [recovery]

Options: --json FILE saves the results. --full-flush makes macOS push every commit to the drive,
which it doesn't do by default.

It starts its own temporary PostgreSQL server with normal durability settings. Worker processes
are real, and models and tools are stand-ins that wait for a fixed time.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg

from agent_harness.engine import Engine
from agent_harness.models import CallOutcome, Finish, OutcomeKind, ToolCall
from agent_harness.policy import ToolPolicy
from agent_harness.store import Store
from agent_harness.worker import Worker

POLICIES = {"work": ToolPolicy(recovery="read_only", timeout_seconds=600)}


class BenchAgent:
    """Makes a fixed number of calls, waiting before each decision as a model would."""

    async def next_step(self, context):
        await asyncio.sleep(context.input["model_seconds"])
        if len(context.history) >= context.input["steps"]:
            return Finish()
        return ToolCall("work")


class BenchGateway:
    def __init__(self, seconds=0.0):
        self.seconds = seconds

    async def list_tools(self):
        return ()

    async def call(self, tool, arguments, key, policy, before_send):
        before_send()
        await asyncio.sleep(self.seconds)
        return CallOutcome(OutcomeKind.SUCCEEDED, {"ok": True})


@contextmanager
def temporary_postgres(full_flush):
    root = tempfile.mkdtemp(prefix="ah-")
    quiet = {"check": True, "stdout": subprocess.DEVNULL}
    pg_ctl = ["pg_ctl", "-D", f"{root}/data", "-w"]
    try:
        subprocess.run(["initdb", "-D", f"{root}/data", "-U", "bench", "-A", "trust"], **quiet)
        options = f"-c listen_addresses='' -c max_connections=300 -k {root}"
        if full_flush:
            options += " -c wal_sync_method=fsync_writethrough"
        subprocess.run([*pg_ctl, "-l", f"{root}/log", "-o", options, "start"], **quiet)
        try:
            yield f"host={root} user=bench dbname=postgres"
        finally:
            subprocess.run([*pg_ctl, "-m", "immediate", "stop"], **quiet)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def engine_for(store, agent, *, tool_seconds=0.0, **options):
    return Engine(store, BenchGateway(tool_seconds), {agent: BenchAgent()}, POLICIES, **options)


async def worker_process(dsn, agent, concurrency, tool_seconds, lease_seconds):
    """Connects, says so, and waits to be told to start, so start-up time isn't measured."""
    async with Store(dsn, lease_seconds=lease_seconds, pool_size=10) as store:
        print("ready", flush=True)
        await asyncio.to_thread(sys.stdin.readline)
        engine = engine_for(store, agent, tool_seconds=tool_seconds)
        await Worker(engine, concurrency=concurrency).run_forever()


@contextmanager
def worker_processes(count, dsn, agent, *, concurrency, tool_seconds=0.0, lease_seconds=30.0):
    command = [sys.executable, __file__, "--worker", dsn, agent]
    command += [str(concurrency), str(tool_seconds), str(lease_seconds)]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}
    processes = [subprocess.Popen(command, **pipes) for _ in range(count)]
    try:
        for process in processes:
            assert process.stdout.readline() == "ready\n", "a worker failed to start"
        yield processes
    finally:
        for process in processes:
            process.kill()
            process.communicate()


def start(processes):
    for process in processes:
        process.stdin.write("go\n")
        process.stdin.flush()


async def count(dsn, where, *values):
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(f"SELECT count(*) FROM {where}", values)
        return (await cursor.fetchone())[0]


async def wait_until(condition, *, seconds):
    async with asyncio.timeout(seconds):
        while not await condition():  # noqa: ASYNC110 - the state is in another process
            await asyncio.sleep(0.05)


def summary(samples):
    ordered = sorted(samples)
    return {
        "samples": len(ordered),
        "median": statistics.median(ordered),
        "p95": ordered[round(0.95 * (len(ordered) - 1))],
        "max": ordered[-1],
    }


async def measure_overhead(dsn):
    """Time per step when the model and tool take no time, so all of it is the harness."""
    marks = []

    def hook(name, _):
        if name == "decision_saved":
            marks.append(time.perf_counter())

    results = {}
    async with Store(dsn) as store:
        worker = Worker(engine_for(store, "overhead", hooks=[hook]))
        await store.submit("overhead", {"steps": 20, "model_seconds": 0})
        await worker.run_once()  # warm up
        for label, runs, steps, first in (("short", 20, 20, 0), ("long", 3, 200, 150)):
            gaps = []
            for _ in range(runs):
                marks.clear()
                run_id = await store.submit(
                    "overhead", {"steps": steps, "model_seconds": 0}, max_steps=steps
                )
                await worker.run_once()
                assert (await store.get_run(run_id))["status"] == "succeeded"
                pairs = list(zip(marks, marks[1:], strict=False))
                gaps += [(after - before) * 1000 for before, after in pairs[first:]]
            results[label] = summary(gaps)
    return results


async def run_workers(dsn, agent, processes, *, runs, concurrency, job, tool_seconds):
    """Queue some runs, then time worker processes finishing them. Returns seconds."""
    async with Store(dsn) as store:
        await asyncio.gather(*(store.submit(agent, job) for _ in range(runs)))
    options = {"concurrency": concurrency, "tool_seconds": tool_seconds}
    with worker_processes(processes, dsn, agent, **options) as workers:
        began = time.time()
        start(workers)

        async def all_done():
            return await count(dsn, "runs WHERE agent = %s AND status = 'succeeded'", agent) == runs

        await wait_until(all_done, seconds=60)
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(
            """SELECT extract(epoch FROM max(updated_at))::float8, sum(lease_token)
               FROM runs WHERE agent = %s""",
            (agent,),
        )
        ended, claims = await cursor.fetchone()
    assert claims == runs, "a healthy run was claimed twice"
    return ended - began


async def measure_throughput(dsn):
    """Finished runs per minute as worker processes are added."""
    steps, model_seconds, tool_seconds, concurrency = 5, 0.4, 0.1, 20
    ideal_run = steps * (model_seconds + tool_seconds) + model_seconds
    results = []
    for processes in (1, 2, 4, 8):
        runs = processes * concurrency * 2
        seconds = await run_workers(
            dsn,
            f"throughput-{processes}",
            processes,
            runs=runs,
            concurrency=concurrency,
            job={"steps": steps, "model_seconds": model_seconds},
            tool_seconds=tool_seconds,
        )
        ideal = processes * concurrency / ideal_run
        results.append(
            {
                "workers": processes,
                "runs_per_minute": runs / seconds * 60,
                "steps_per_second": runs * steps / seconds,
                "share_of_ideal": runs / seconds / ideal,
            }
        )
    return results


async def measure_ceiling(dsn):
    """Steps per second when nothing waits, so the workers and database are the limit."""
    results = []
    for processes in (1, 2, 4, 6):
        runs, steps = processes * 40, 20
        seconds = await run_workers(
            dsn,
            f"ceiling-{processes}",
            processes,
            runs=runs,
            concurrency=8,
            job={"steps": steps, "model_seconds": 0},
            tool_seconds=0,
        )
        results.append({"workers": processes, "steps_per_second": runs * steps / seconds})
    return results


async def recover_once(dsn, lease_seconds, trial, delay):
    """Kill a worker during a tool call. Return how long each run waited to be picked up."""
    agent, runs = f"recovery-{lease_seconds}-{trial}", 4
    claimed = {}

    def hook(name, run_id):
        if name == "claimed":
            claimed.setdefault(run_id, time.time())

    async with Store(dsn, lease_seconds=lease_seconds, pool_size=5) as store:
        run_ids = [await store.submit(agent, {"steps": 1, "model_seconds": 0}) for _ in range(runs)]
        options = {"concurrency": runs, "tool_seconds": 500, "lease_seconds": lease_seconds}
        with worker_processes(1, dsn, agent, **options) as (victim,):
            start([victim])
            started = "steps JOIN runs ON id = run_id WHERE agent = %s AND steps.status = 'started'"

            async def all_started():
                return await count(dsn, started, agent) == runs

            await wait_until(all_started, seconds=20)
            standby = Worker(engine_for(store, agent, hooks=[hook]), concurrency=runs)
            task = asyncio.create_task(standby.run_forever())
            await asyncio.sleep(delay)
            assert not claimed, "the standby took a run from a healthy worker"
            killed = time.time()
            victim.kill()

            async def all_done():
                finished = "runs WHERE agent = %s AND status = 'succeeded'"
                return await count(dsn, finished, agent) == runs

            try:
                await wait_until(all_done, seconds=lease_seconds * 2 + 20)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    return [claimed[run_id] - killed for run_id in run_ids]


async def measure_recovery(dsn):
    """Kills land at random points between heartbeats, as real crashes would."""
    rng = random.Random(1)
    jobs = {
        lease: [
            recover_once(dsn, lease, trial, rng.uniform(0.4, 0.4 + lease / 3)) for trial in range(5)
        ]
        for lease in (2, 5, 15)
    }
    results = []
    # Workers are mostly idle here, so the trials barely affect each other.
    done = await asyncio.gather(*(asyncio.gather(*trials) for trials in jobs.values()))
    for lease, trials in zip(jobs, done, strict=True):
        waits = [wait for trial in trials for wait in trial]
        results.append({"lease_seconds": lease, "min": min(waits), **summary(waits)})
    return results


def report(results):
    if overhead := results.get("overhead"):
        print("\n| Harness time per step | Median | p95 | Steps timed |\n|---|---|---|---|")
        for label, key in (("First 20 steps", "short"), ("Steps 150 to 200", "long")):
            row = overhead[key]
            print(f"| {label} | {row['median']:.1f} ms | {row['p95']:.1f} ms | {row['samples']} |")
    if throughput := results.get("throughput"):
        print("\n| Worker processes | Runs per minute | Steps per second | Share of ideal |")
        print("|---|---|---|---|")
        for row in throughput:
            print(
                f"| {row['workers']} | {row['runs_per_minute']:,.0f} "
                f"| {row['steps_per_second']:.0f} | {row['share_of_ideal']:.0%} |"
            )
    if ceiling := results.get("ceiling"):
        print("\n| Worker processes, no waiting | Steps per second |\n|---|---|")
        for row in ceiling:
            print(f"| {row['workers']} | {row['steps_per_second']:,.0f} |")
    if recovery := results.get("recovery"):
        print(
            "\n| Lease | Fastest | Median | p95 | Slowest | Recovered |\n|---|---|---|---|---|---|"
        )
        for row in recovery:
            cells = " | ".join(f"{row[key]:.1f} s" for key in ("min", "median", "p95", "max"))
            print(f"| {row['lease_seconds']} s | {cells} | {row['samples']} of {row['samples']} |")


MEASURES = {
    "overhead": measure_overhead,
    "throughput": measure_throughput,
    "ceiling": measure_ceiling,
    "recovery": measure_recovery,
}


async def main(names, full_flush):
    results = {}
    with temporary_postgres(full_flush) as dsn:
        async with Store(dsn) as store:
            await store.migrate()
        # One at a time, so they don't slow each other down.
        for name in names or MEASURES:
            began = time.perf_counter()
            results[name] = await MEASURES[name](dsn)
            print(f"{name}: took {time.perf_counter() - began:.0f} s", file=sys.stderr)
    return results


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        dsn, agent, concurrency, tool_seconds, lease = sys.argv[2:]
        try:
            asyncio.run(
                worker_process(dsn, agent, int(concurrency), float(tool_seconds), float(lease))
            )
        except KeyboardInterrupt:
            pass
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("names", nargs="*", metavar="|".join(MEASURES))
        parser.add_argument("--json", type=Path)
        parser.add_argument("--full-flush", action="store_true")
        args = parser.parse_args()
        if unknown := set(args.names) - set(MEASURES):
            parser.error(f"unknown benchmark: {', '.join(unknown)}")
        results = asyncio.run(main(args.names, args.full_flush))
        report(results)
        if args.json:
            args.json.write_text(json.dumps(results, indent=2))
