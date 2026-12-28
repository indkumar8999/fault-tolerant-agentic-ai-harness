"""All durable state. Every write by a worker is fenced by its lease token."""

from __future__ import annotations

import json
import math
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .compaction import CompactionRecord
from .models import (
    CallOutcome,
    Finish,
    Lease,
    LeaseLost,
    OutcomeKind,
    RunStatus,
    StepRecord,
    StepStatus,
    ToolCall,
    Turn,
)

_SCHEMA_LOCK = 7_301_551


class RequestKeyConflict(Exception):
    """The request key was already used for a different run."""


class InvalidRunState(Exception):
    """The run is not in a state that allows the request."""


class NotFound(InvalidRunState):
    """There is no such run or approval."""


def _clean(value: Any) -> Any:
    """Make a value storable as jsonb, which rejects NUL characters, NaN and infinity."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {_clean(str(key)): _clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(item) for item in value]
    return value


def _json(value: Any) -> str:
    return json.dumps(_clean(value), allow_nan=False)


class Store:
    def __init__(self, dsn: str, *, lease_seconds: float = 30, pool_size: int = 10) -> None:
        self.lease_seconds = lease_seconds
        self._pool = AsyncConnectionPool(
            dsn,
            min_size=1,
            max_size=pool_size,
            open=False,
            kwargs={"row_factory": dict_row},
            check=AsyncConnectionPool.check_connection,
        )

    async def __aenter__(self) -> Store:
        await self._pool.open(wait=True)
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._pool.close()

    async def migrate(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK,))
            schema = files("agent_harness").joinpath("schema.sql").read_text()
            await conn.execute(schema)

    async def ping(self) -> None:
        async with self._pool.connection(timeout=5) as conn:
            await conn.execute("SELECT 1")

    # Client operations

    async def submit(
        self, agent: str, input: Any, *, request_key: str | None = None, max_steps: int = 50
    ) -> UUID:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """INSERT INTO runs (agent, input, request_key, max_steps)
                   VALUES (%s, %s::jsonb, %s, %s)
                   ON CONFLICT (request_key) DO NOTHING RETURNING id""",
                (agent, _json(input), request_key, max_steps),
            )
            if row := await cur.fetchone():
                return row["id"]
            cur = await conn.execute(
                """SELECT id, agent = %s AND input = %s::jsonb AND max_steps = %s AS same
                   FROM runs WHERE request_key = %s""",
                (agent, _json(input), max_steps, request_key),
            )
            row = await cur.fetchone()
            if not row["same"]:
                raise RequestKeyConflict(request_key)
            return row["id"]

    async def get_run(self, run_id: UUID) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
        if row is None:
            raise NotFound(f"no run {run_id}")
        return row

    async def list_runs(self, status: RunStatus | None, limit: int) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT * FROM runs WHERE %(status)s::text IS NULL OR status = %(status)s
                   ORDER BY created_at DESC LIMIT %(limit)s""",
                {"status": status, "limit": limit},
            )
            return await cur.fetchall()

    async def pending_approvals(self, run_id: UUID | None = None) -> list[dict[str, Any]]:
        """Calls waiting for a person, oldest first, with exactly what would be sent."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT a.id, a.run_id, a.seq, s.tool, s.arguments, a.created_at
                   FROM approvals a JOIN steps s USING (run_id, seq) JOIN runs r ON r.id = a.run_id
                   WHERE a.status = 'pending' AND r.status = 'paused'
                       AND (%(run)s::uuid IS NULL OR a.run_id = %(run)s)
                   ORDER BY a.created_at""",
                {"run": run_id},
            )
            return await cur.fetchall()

    async def decide_approval(
        self, approval_id: UUID, *, approve: bool, note: str | None = None
    ) -> UUID:
        """Record a person's answer and queue the run again. Returns the run's id.

        Repeating the same answer does nothing. A different answer is refused.
        """
        answer = "approved" if approve else "rejected"
        async with self._pool.connection() as conn:
            # Lock the run first, as every other writer does.
            cur = await conn.execute(
                """SELECT id, status FROM runs
                   WHERE id = (SELECT run_id FROM approvals WHERE id = %s) FOR UPDATE""",
                (approval_id,),
            )
            run = await cur.fetchone()
            if run is None:
                raise NotFound(f"no approval {approval_id}")
            cur = await conn.execute(
                "SELECT seq, status FROM approvals WHERE id = %s", (approval_id,)
            )
            approval = await cur.fetchone()
            if approval["status"] == answer:
                return run["id"]
            if approval["status"] != "pending":
                raise InvalidRunState(f"this call was already {approval['status']}")
            if run["status"] != RunStatus.PAUSED:
                raise InvalidRunState(f"the run is {run['status']}, not waiting for approval")
            await conn.execute(
                "UPDATE approvals SET status = %s, note = %s, decided_at = now() WHERE id = %s",
                (answer, _clean(note), approval_id),
            )
            if not approve:
                await conn.execute(
                    """UPDATE steps SET status = 'failed', outcome = %s::jsonb, updated_at = now()
                       WHERE run_id = %s AND seq = %s""",
                    (_json({"rejected_by": "human", "note": note}), run["id"], approval["seq"]),
                )
            await self._requeue(conn, run["id"])
            return run["id"]

    async def attempts(self, *run_ids: UUID) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM attempts WHERE run_id = ANY(%s) ORDER BY run_id, seq, attempt",
                (list(run_ids),),
            )
            return await cur.fetchall()

    async def history(self, run_id: UUID) -> list[StepRecord]:
        return (await self.histories([run_id]))[run_id]

    async def histories(self, run_ids: Sequence[UUID]) -> dict[UUID, list[StepRecord]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT s.run_id, s.seq, s.tool, s.arguments, s.status, s.outcome, s.tries,
                          s.agent_state, s.tokens,
                          p.status AS approval,
                          extract(epoch FROM clock_timestamp() - a.started_at)::float8
                              AS seconds_since_start
                   FROM steps s
                   LEFT JOIN approvals p ON p.run_id = s.run_id AND p.seq = s.seq
                   LEFT JOIN LATERAL (
                       SELECT started_at FROM attempts
                       WHERE run_id = s.run_id AND seq = s.seq
                       ORDER BY attempt DESC LIMIT 1
                   ) a ON true
                   WHERE s.run_id = ANY(%s) ORDER BY s.seq""",
                (list(run_ids),),
            )
            rows = await cur.fetchall()
        histories: dict[UUID, list[StepRecord]] = {run_id: [] for run_id in run_ids}
        for row in rows:
            run_id, status = row.pop("run_id"), StepStatus(row.pop("status"))
            histories[run_id].append(StepRecord(**row, status=status))
        return histories

    async def earlier_turns(self, conversation_id: UUID, before: int) -> list[Turn]:
        """The conversation so far. Finished turns never change."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT id, input, status, result, reason, reply_state FROM runs
                   WHERE conversation_id = %s AND turn < %s ORDER BY turn""",
                (conversation_id, before),
            )
            rows = await cur.fetchall()
        histories = await self.histories([row["id"] for row in rows])
        return [
            Turn(
                run_id=row["id"],
                input=row["input"],
                status=RunStatus(row["status"]),
                result=row["result"],
                reason=row["reason"],
                reply_state=row["reply_state"],
                steps=tuple(histories[row["id"]]),
            )
            for row in rows
        ]

    # Conversations

    async def create_conversation(self, agent: str, *, max_tokens: int = 1_000_000) -> UUID:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO conversations (agent, max_tokens) VALUES (%s, %s) RETURNING id",
                (agent, max_tokens),
            )
            return (await cur.fetchone())["id"]

    async def get_conversation(self, conversation_id: UUID) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            return await self._conversation(conn, conversation_id)

    async def _conversation(
        self, conn: AsyncConnection, conversation_id: UUID, lock: str = ""
    ) -> dict[str, Any]:
        cur = await conn.execute(
            f"SELECT * FROM conversations WHERE id = %s {lock}", (conversation_id,)
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFound(f"no conversation {conversation_id}")
        cur = await conn.execute(
            """SELECT (coalesce(sum(r.reply_tokens), 0)
                   + coalesce(sum((SELECT sum(tokens) FROM steps WHERE run_id = r.id)), 0)
                   + coalesce(sum((SELECT sum(tokens) FROM compactions WHERE run_id = r.id)), 0)
                   )::bigint AS tokens_used
               FROM runs r WHERE conversation_id = %s""",
            (conversation_id,),
        )
        return {**row, **(await cur.fetchone())}

    async def send_message(
        self,
        conversation_id: UUID,
        text: str,
        *,
        request_key: str | None = None,
        max_steps: int = 50,
    ) -> UUID:
        """Add a turn. It runs once every earlier turn has finished. Returns the run's id."""
        key = f"conversation:{conversation_id}:{request_key}" if request_key else None
        async with self._pool.connection() as conn:
            # The lock gives messages that arrive together an order.
            conversation = await self._conversation(conn, conversation_id, "FOR NO KEY UPDATE")
            if key:
                cur = await conn.execute(
                    """SELECT id, input = %s::jsonb AND max_steps = %s AS same
                       FROM runs WHERE request_key = %s""",
                    (_json(text), max_steps, key),
                )
                if row := await cur.fetchone():
                    if not row["same"]:
                        raise RequestKeyConflict(request_key)
                    return row["id"]
            if conversation["status"] == "closed":
                raise InvalidRunState("this conversation is closed")
            if conversation["tokens_used"] >= conversation["max_tokens"]:
                raise InvalidRunState(
                    f"this conversation used its limit of {conversation['max_tokens']} tokens"
                )
            cur = await conn.execute(
                """INSERT INTO runs (agent, input, request_key, max_steps, conversation_id, turn)
                   SELECT %s, %s::jsonb, %s, %s, %s, coalesce(max(turn), 0) + 1
                   FROM runs WHERE conversation_id = %s
                   RETURNING id""",
                (
                    conversation["agent"],
                    _json(text),
                    key,
                    max_steps,
                    conversation_id,
                    conversation_id,
                ),
            )
            return (await cur.fetchone())["id"]

    async def list_turns(
        self, conversation_id: UUID, *, after: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            await self._conversation(conn, conversation_id)
            cur = await conn.execute(
                """SELECT * FROM runs WHERE conversation_id = %s AND turn > %s
                   ORDER BY turn LIMIT %s""",
                (conversation_id, after, limit),
            )
            return await cur.fetchall()

    async def latest_turns(self, conversation_id: UUID, limit: int) -> list[dict[str, Any]]:
        """The newest turns, oldest first."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT * FROM (
                       SELECT * FROM runs WHERE conversation_id = %s ORDER BY turn DESC LIMIT %s
                   ) latest ORDER BY turn""",
                (conversation_id, limit),
            )
            return await cur.fetchall()

    async def list_conversations(self, limit: int) -> list[dict[str, Any]]:
        """The most recently used conversations, with their first message as a title."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT c.id, c.agent, c.status, c.created_at,
                          first.input AS title,
                          -- A paused turn holds up the ones after it, so it matters most.
                          CASE WHEN EXISTS (
                              SELECT 1 FROM runs WHERE conversation_id = c.id AND status = 'paused'
                          ) THEN 'paused' ELSE last.status END AS current_status,
                          coalesce(last.turn, 0) AS turns,
                          coalesce(last.updated_at, c.created_at) AS updated_at
                   FROM conversations c
                   LEFT JOIN runs first ON first.conversation_id = c.id AND first.turn = 1
                   LEFT JOIN LATERAL (
                       SELECT status, turn, updated_at FROM runs
                       WHERE conversation_id = c.id ORDER BY turn DESC LIMIT 1
                   ) last ON true
                   ORDER BY updated_at DESC LIMIT %s""",
                (limit,),
            )
            return await cur.fetchall()

    async def close_conversation(self, conversation_id: UUID) -> None:
        """Refuse new messages. Turns that were already sent still finish."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE conversations SET status = 'closed' WHERE id = %s", (conversation_id,)
            )
            if cur.rowcount == 0:
                raise NotFound(f"no conversation {conversation_id}")

    async def compactions(
        self, run_id: UUID, conversation_id: UUID | None = None
    ) -> list[CompactionRecord]:
        """Those made by one run, or by every turn of its conversation."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT run_id, upto_seq, made_at_seq, pinned_seq, strategy, summary, tokens
                   FROM compactions
                   WHERE run_id = %(run)s OR run_id IN (
                       SELECT id FROM runs WHERE conversation_id = %(conversation)s::uuid)
                   ORDER BY id""",
                {"run": run_id, "conversation": conversation_id},
            )
            return [CompactionRecord(**row) for row in await cur.fetchall()]

    async def cancel(self, run_id: UUID) -> RunStatus:
        """Cancel now if no worker holds the run, else ask its worker to stop."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE runs SET
                       cancel_requested = true,
                       status = CASE WHEN status = 'running' THEN status ELSE 'cancelled' END,
                       updated_at = now()
                   WHERE id = %s AND status IN ('queued', 'waiting', 'paused', 'running')
                   RETURNING status""",
                (run_id,),
            )
            row = await cur.fetchone()
        if row is None:
            raise InvalidRunState(f"run {run_id} is missing or already finished")
        return RunStatus(row["status"])

    async def resolve(self, run_id: UUID, action: str, value: Any = None) -> None:
        """Apply a human's decision to a paused run and queue it again.

        "succeeded" and "failed" settle the open step. "retry" allows it to be sent again.
        """
        if action not in ("succeeded", "failed", "retry"):
            raise ValueError(f"unknown action {action!r}")
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT status FROM runs WHERE id = %s FOR UPDATE", (run_id,))
            row = await cur.fetchone()
            if row is None or row["status"] != RunStatus.PAUSED:
                raise InvalidRunState(f"run {run_id} is not paused")
            cur = await conn.execute(
                "SELECT 1 FROM approvals WHERE run_id = %s AND status = 'pending'", (run_id,)
            )
            if await cur.fetchone():
                raise InvalidRunState(f"run {run_id} is waiting for a call to be approved")
            open_step = """run_id = %s AND status IN ('decided', 'started', 'unknown')"""
            if action == "retry":
                await conn.execute(
                    f"UPDATE steps SET status = 'decided', tries = 0, updated_at = now() "
                    f"WHERE {open_step}",
                    (run_id,),
                )
            else:
                cur = await conn.execute(
                    f"UPDATE steps SET status = %s, outcome = %s::jsonb, updated_at = now() "
                    f"WHERE {open_step}",
                    (action, _json({"resolved_by": "human", "value": value}), run_id),
                )
                if cur.rowcount == 0:
                    raise InvalidRunState(f"run {run_id} has no open step to settle")
            await self._requeue(conn, run_id)

    async def _requeue(self, conn: AsyncConnection, run_id: UUID) -> None:
        await conn.execute(
            """UPDATE runs SET status = 'queued', wake_at = now(), reason = NULL,
                   crashes = 0, failures = 0, updated_at = now() WHERE id = %s""",
            (run_id,),
        )

    # Worker operations

    async def claim(self, owner: str, agents: Sequence[str]) -> Lease | None:
        """Take one run that is ready, or whose worker stopped renewing its lease."""
        sent = time.monotonic()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE runs SET
                       crashes = crashes + (status = 'running')::int,
                       status = 'running',
                       lease_owner = %s,
                       lease_token = lease_token + 1,
                       lease_expires_at = now() + make_interval(secs => %s),
                       updated_at = now()
                   WHERE id = (
                       SELECT id FROM runs r
                       WHERE agent = ANY(%s) AND (
                           (status IN ('queued', 'waiting') AND wake_at <= now())
                           OR (status = 'running' AND lease_expires_at < now()))
                           -- One turn at a time, in order. Finished turns never reopen.
                           AND NOT EXISTS (
                               SELECT 1 FROM runs earlier
                               WHERE earlier.conversation_id = r.conversation_id
                                   AND earlier.turn < r.turn
                                   AND earlier.status NOT IN ('succeeded', 'failed', 'cancelled'))
                       ORDER BY wake_at LIMIT 1
                       FOR UPDATE SKIP LOCKED)
                   RETURNING id, lease_token, agent, input, max_steps, crashes, failures,
                       conversation_id, turn""",
                (owner, self.lease_seconds, list(agents)),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return Lease(
            run_id=row["id"],
            token=row["lease_token"],
            agent=row["agent"],
            input=row["input"],
            max_steps=row["max_steps"],
            crashes=row["crashes"],
            failures=row["failures"],
            conversation_id=row["conversation_id"],
            turn=row["turn"],
            deadline=sent + self.lease_seconds,
        )

    @asynccontextmanager
    async def _fenced(self, lease: Lease) -> AsyncIterator[tuple[AsyncConnection, bool]]:
        """Open a transaction that proves the lease is current, and renews it.

        The update locks the run's row, so ownership can't change before the commit.
        """
        sent = time.monotonic()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE runs SET lease_expires_at = now() + make_interval(secs => %s),
                       updated_at = now()
                   WHERE id = %s AND lease_token = %s AND status = 'running'
                   RETURNING cancel_requested""",
                (self.lease_seconds, lease.run_id, lease.token),
            )
            row = await cur.fetchone()
            if row is None:
                raise LeaseLost(f"run {lease.run_id} is no longer held with token {lease.token}")
            yield conn, row["cancel_requested"]
        lease.deadline = max(lease.deadline, sent + self.lease_seconds)

    async def renew(self, lease: Lease) -> bool:
        """Extend the lease. Returns whether someone asked to cancel the run."""
        async with self._fenced(lease) as (_, cancel_requested):
            return cancel_requested

    async def save_decision(self, lease: Lease, seq: int, call: ToolCall) -> None:
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """INSERT INTO steps (run_id, seq, tool, arguments, agent_state, tokens)
                   VALUES (%s, %s, %s, %s::jsonb, %s::json, %s)""",
                (
                    lease.run_id,
                    seq,
                    _clean(call.tool),
                    _json(call.arguments),
                    json.dumps(call.agent_state, allow_nan=False),
                    call.tokens,
                ),
            )
            await self._mark_progress(conn, lease)

    async def save_compaction(self, lease: Lease, record: CompactionRecord) -> None:
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """INSERT INTO compactions
                       (run_id, upto_seq, made_at_seq, pinned_seq, strategy, summary, tokens)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (
                    lease.run_id,
                    record.upto_seq,
                    record.made_at_seq,
                    record.pinned_seq,
                    record.strategy,
                    _clean(record.summary),
                    record.tokens,
                ),
            )
            await self._mark_progress(conn, lease)

    async def request_approval(self, lease: Lease, seq: int, reason: str) -> None:
        """Ask a person about a call, and pause the run until they answer."""
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """INSERT INTO approvals (run_id, seq) VALUES (%s, %s)
                   ON CONFLICT (run_id, seq) DO NOTHING""",
                (lease.run_id, seq),
            )
            await self._set_stopped(conn, lease, RunStatus.PAUSED, None, reason)

    async def begin_attempt(self, lease: Lease, seq: int) -> int:
        """Record the intent to call a tool. Must commit before the call is sent."""
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """UPDATE attempts SET status = 'unknown', finished_at = now()
                   WHERE run_id = %s AND seq = %s AND status = 'started'""",
                (lease.run_id, seq),
            )
            await conn.execute(
                """UPDATE steps SET status = 'started', tries = tries + 1, updated_at = now()
                   WHERE run_id = %s AND seq = %s""",
                (lease.run_id, seq),
            )
            cur = await conn.execute(
                """INSERT INTO attempts (run_id, seq, attempt, lease_token)
                   SELECT %s, %s, coalesce(max(attempt), 0) + 1, %s
                   FROM attempts WHERE run_id = %s AND seq = %s
                   RETURNING attempt""",
                (lease.run_id, seq, lease.token, lease.run_id, seq),
            )
            return (await cur.fetchone())["attempt"]

    async def end_attempt(self, lease: Lease, seq: int, attempt: int, outcome: CallOutcome) -> None:
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """UPDATE attempts SET status = %s, detail = %s::jsonb, finished_at = now()
                   WHERE run_id = %s AND seq = %s AND attempt = %s""",
                (outcome.kind, _json(outcome.value), lease.run_id, seq, attempt),
            )
            if outcome.kind in (OutcomeKind.SUCCEEDED, OutcomeKind.FAILED):
                cur = await conn.execute(
                    """SELECT EXISTS (SELECT 1 FROM attempts WHERE run_id = %s AND seq = %s
                           AND status = 'unknown') AS uncertain""",
                    (lease.run_id, seq),
                )
                uncertain = (await cur.fetchone())["uncertain"]
                value = outcome.value
                if outcome.kind is OutcomeKind.FAILED and uncertain:
                    value = {
                        "error": value,
                        "note": "An earlier attempt had no clear outcome and may have worked.",
                    }
                await self._settle(conn, lease, seq, StepStatus(outcome.kind), value)
                return
            # An unsent attempt changes nothing, but an earlier one may still be unresolved.
            await conn.execute(
                """UPDATE steps SET updated_at = now(), status = CASE WHEN EXISTS (
                           SELECT 1 FROM attempts WHERE run_id = %s AND seq = %s
                           AND status = 'unknown') THEN 'unknown' ELSE 'decided' END
                   WHERE run_id = %s AND seq = %s""",
                (lease.run_id, seq, lease.run_id, seq),
            )

    async def settle_step(self, lease: Lease, seq: int, status: StepStatus, value: Any) -> None:
        """Close a step without a new attempt."""
        async with self._fenced(lease) as (conn, _):
            await self._settle(conn, lease, seq, status, value)

    async def release(
        self, lease: Lease, delay_seconds: float, reason: str, *, failed: bool = False
    ) -> None:
        """Give the run up until a saved wake-up time. Any worker may continue it."""
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                """UPDATE runs SET status = 'waiting', reason = %s, lease_owner = NULL,
                       wake_at = now() + make_interval(secs => %s),
                       failures = failures + %s
                   WHERE id = %s""",
                (_clean(reason), delay_seconds, int(failed), lease.run_id),
            )

    async def pause(self, lease: Lease, reason: str) -> None:
        await self._leave_running(lease, RunStatus.PAUSED, None, reason)

    async def finish(
        self, lease: Lease, status: RunStatus, *, result: Any = None, reason: str | None = None
    ) -> None:
        await self._leave_running(lease, status, result, reason)

    async def succeed(self, lease: Lease, reply: Finish) -> None:
        async with self._fenced(lease) as (conn, _):
            await conn.execute(
                "UPDATE runs SET reply_state = %s::json, reply_tokens = %s WHERE id = %s",
                (json.dumps(reply.agent_state, allow_nan=False), reply.tokens, lease.run_id),
            )
            await self._set_stopped(conn, lease, RunStatus.SUCCEEDED, reply.result, None)

    async def _leave_running(
        self, lease: Lease, status: RunStatus, result: Any, reason: str | None
    ) -> None:
        async with self._fenced(lease) as (conn, _):
            await self._set_stopped(conn, lease, status, result, reason)

    async def _set_stopped(
        self,
        conn: AsyncConnection,
        lease: Lease,
        status: RunStatus,
        result: Any,
        reason: str | None,
    ) -> None:
        await conn.execute(
            """UPDATE runs SET result = %s::jsonb, reason = %s, lease_owner = NULL,
                   status = CASE WHEN cancel_requested AND %s = 'paused'
                            THEN 'cancelled' ELSE %s END
               WHERE id = %s""",
            (_json(result), _clean(reason), status, status, lease.run_id),
        )

    async def _settle(
        self, conn: AsyncConnection, lease: Lease, seq: int, status: StepStatus, value: Any
    ) -> None:
        await conn.execute(
            """UPDATE steps SET status = %s, outcome = %s::jsonb, updated_at = now()
               WHERE run_id = %s AND seq = %s""",
            (status, _json(value), lease.run_id, seq),
        )
        await self._mark_progress(conn, lease)

    async def _mark_progress(self, conn: AsyncConnection, lease: Lease) -> None:
        await conn.execute(
            "UPDATE runs SET crashes = 0, failures = 0 WHERE id = %s", (lease.run_id,)
        )
        lease.crashes = lease.failures = 0
