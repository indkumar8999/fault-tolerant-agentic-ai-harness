"""Drives one run: decide, save, execute, save, repeat. Recovers whatever it finds unfinished."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import psycopg

from .compaction import (
    CompactionRecord,
    CompactionRequest,
    CompactionSettings,
    describe,
    find_strategy,
    plan,
    visible,
)
from .gateway import ToolGateway
from .models import (
    Agent,
    Finish,
    Lease,
    LeaseLost,
    NeedsHuman,
    OutcomeKind,
    RetryLater,
    RunContext,
    RunStatus,
    StepRecord,
    StepStatus,
    ToolCall,
    ToolSpec,
)
from .policy import Action, Recovery, ToolPolicy, decide_recovery, visible_schema
from .store import Store

log = logging.getLogger(__name__)

EventHook = Callable[[str, UUID], None]
Probe = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class EngineSettings:
    agent_timeout_seconds: float = 120
    max_failures: int = 5  # failed agent calls or status checks in a row
    max_crashes: int = 5  # worker deaths in a row
    backoff_seconds: float = 1
    max_backoff_seconds: float = 60


@dataclass
class Engine:
    store: Store
    gateway: ToolGateway
    agents: Mapping[str, Agent]
    policies: Mapping[str, ToolPolicy] = field(default_factory=dict)
    default_policy: ToolPolicy = ToolPolicy()  # for tools that policies doesn't list
    settings: EngineSettings = EngineSettings()
    compaction: Mapping[str, CompactionSettings] = field(default_factory=dict)  # by agent
    hooks: Sequence[EventHook] = ()
    probe: Probe | None = None  # the fault injector's way in; None in production

    async def run(self, lease: Lease) -> None:
        """Work on a run until it finishes, pauses or has to wait."""
        await self._point("claimed", lease)
        if lease.crashes > self.settings.max_crashes:
            await self.store.pause(lease, f"workers stopped {lease.crashes} times in a row")
            return
        while True:
            if await self.store.renew(lease):
                await self.store.finish(lease, RunStatus.CANCELLED)
                return
            steps = await self.store.history(lease.run_id)
            if steps and steps[-1].status.is_open:
                keep_going = await self._continue_step(lease, steps[-1])
            else:
                keep_going = await self._decide(lease, steps)
            if not keep_going:
                return

    async def _decide(self, lease: Lease, steps: list[StepRecord]) -> bool:
        await self._point("before_decision", lease)
        try:
            tools = await self._visible_tools()
        except Exception as error:
            reason = f"tool server unavailable: {error!r}"
            if lease.failures + 1 >= self.settings.max_failures:
                await self.store.pause(lease, reason)
            else:
                await self.store.release(lease, self._backoff(lease.failures), reason, failed=True)
            return False
        try:
            async with asyncio.timeout(self.settings.agent_timeout_seconds):
                context = await self._context(lease, steps, tools)
            async with asyncio.timeout(self.settings.agent_timeout_seconds):
                decision = await self.agents[lease.agent].next_step(context)
            if not isinstance(decision, Finish) and not (
                isinstance(decision, ToolCall)
                and isinstance(decision.tool, str)
                and isinstance(decision.arguments, dict)
            ):
                raise TypeError(f"not a valid decision: {decision!r}")
        except (LeaseLost, psycopg.OperationalError):
            raise  # not the agent's fault
        except NeedsHuman as error:
            await self.store.pause(lease, str(error))
            return False
        except RetryLater as error:
            await self.store.release(lease, error.seconds, str(error))
            return False
        except Exception as error:
            reason = f"agent failed: {error!r}"
            if lease.failures + 1 >= self.settings.max_failures:
                # Paused, not failed: an outage must not throw away the finished steps.
                await self.store.pause(lease, reason)
            else:
                await self.store.release(lease, self._backoff(lease.failures), reason, failed=True)
            return False
        await self._point("decision_made", lease)

        if isinstance(decision, Finish):
            await self.store.finish(lease, RunStatus.SUCCEEDED, result=decision.result)
            await self._point("run_finished", lease)
            return False
        if len(steps) >= lease.max_steps:
            reason = f"reached the limit of {lease.max_steps} steps"
            await self.store.finish(lease, RunStatus.FAILED, reason=reason)
            return False
        await self.store.save_decision(lease, len(steps), decision)
        await self._point("decision_saved", lease)
        return True

    async def _continue_step(self, lease: Lease, step: StepRecord) -> bool:
        policy = self.policies.get(step.tool, self.default_policy)
        if step.status is StepStatus.DECIDED:
            if policy.requires_approval and step.approval != "approved":
                reason = f"step {step.seq} ({step.tool}) needs approval"
                await self.store.request_approval(lease, step.seq, reason)
                await self._point("approval_requested", lease)
                return False
            if step.tries < policy.max_tries:
                return await self._execute(lease, step, policy)
            value = "the tool server could not be reached; the call was never sent"
            await self.store.settle_step(lease, step.seq, StepStatus.FAILED, value)
            return True

        key = _key(lease, step)
        # A worker that vanished may have frozen after saving its intent, and can send the
        # call at any time until its lease ends. A live worker saw the call time out.
        settled_in = policy.timeout_seconds + policy.settle_seconds
        if step.status is StepStatus.STARTED:
            settled_in += self.store.lease_seconds
        settled_in -= step.seconds_since_start or 0
        value = None
        action = decide_recovery(policy, step.tries)
        if action is Action.CHECK:
            check, value = await self.gateway.check(key, policy)
            action = decide_recovery(policy, step.tries, check, may_still_land=settled_in > 0)
        log.info("run %s step %d: recovery chose %s", lease.run_id, step.seq, action)

        match action:
            case Action.RETRY:
                return await self._execute(lease, step, policy)
            case Action.USE_CHECKED_RESULT:
                await self.store.settle_step(lease, step.seq, StepStatus.SUCCEEDED, value)
                return True
            case Action.GIVE_UP:
                value = f"no answer after {step.tries} tries"
                await self.store.settle_step(lease, step.seq, StepStatus.FAILED, value)
                return True
            case Action.CHECK_LATER:
                if settled_in > 0:
                    await self.store.release(lease, settled_in, "waiting to re-check a tool call")
                    return False
                if lease.failures + 1 < self.settings.max_failures:
                    reason = f"status check was unclear: {value!r}"
                    delay = self._backoff(lease.failures)
                    await self.store.release(lease, delay, reason, failed=True)
                    return False
        await self.store.pause(
            lease, f"step {step.seq} ({step.tool}) may or may not have taken effect"
        )
        return False

    async def _execute(self, lease: Lease, step: StepRecord, policy: ToolPolicy) -> bool:
        attempt = await self.store.begin_attempt(lease, step.seq)
        await self._point("intent_saved", lease)
        # This worker may have been frozen since the save, so check again just before sending.
        outcome = await self.gateway.call(
            step.tool, step.arguments, _key(lease, step), policy, lease.ensure_live
        )
        await self._point("tool_called", lease)
        await self.store.end_attempt(lease, step.seq, attempt, outcome)
        await self._point("outcome_saved", lease)

        if outcome.kind in (OutcomeKind.SUCCEEDED, OutcomeKind.FAILED):
            return True
        if outcome.kind is OutcomeKind.UNKNOWN and policy.recovery is Recovery.UNSAFE:
            return True  # nothing to wait for: the next pass pauses the run
        delay = self._backoff(step.tries)
        await self.store.release(lease, delay, f"{step.tool}: {outcome.value}")
        return False

    async def _context(
        self, lease: Lease, steps: list[StepRecord], tools: tuple[ToolSpec, ...]
    ) -> RunContext:
        """Build what the agent sees, first compacting the history if it has grown too big."""
        records = await self.store.compactions(lease.run_id) if steps else []
        view = visible(steps, records)
        settings = self.compaction.get(lease.agent, CompactionSettings())
        strategy = find_strategy(settings.strategy)
        upto = plan(settings, view) if strategy else None
        if upto is not None:
            start = len(view.hidden)
            request = CompactionRequest(
                lease.input,
                view.summary,
                tuple(steps[start:upto]),
                self.agents[lease.agent],
                settings.options,
            )
            made = await strategy(request)
            await self._point("compaction_made", lease)
            record = CompactionRecord(
                upto, len(steps), settings.strategy, made.summary, made.tokens
            )
            await self.store.save_compaction(lease, record)
            await self._point("compaction_saved", lease)
            log.info("run %s: compacted steps before %d", lease.run_id, upto)
            records.append(record)
            view = visible(steps, records)
        spent = sum(step.tokens for step in steps) + sum(record.tokens for record in records)
        return RunContext(
            lease.run_id,
            lease.input,
            view.steps,
            tools,
            describe(view, self.policies, self.default_policy),
            steps_taken=len(steps),
            tokens_used=spent,
            compacted_at=view.made_at_seq,
        )

    async def _visible_tools(self) -> tuple[ToolSpec, ...]:
        return tuple(
            ToolSpec(
                tool.name,
                tool.description,
                visible_schema(
                    tool.input_schema, self.policies.get(tool.name, self.default_policy)
                ),
            )
            for tool in await self.gateway.list_tools()
        )

    def _backoff(self, failures: int) -> float:
        ceiling = min(
            self.settings.backoff_seconds * 2 ** min(failures, 20),
            self.settings.max_backoff_seconds,
        )
        return ceiling * random.uniform(0.5, 1)

    async def _point(self, name: str, lease: Lease) -> None:
        for hook in self.hooks:
            try:
                hook(name, lease.run_id)
            except Exception:
                log.exception("event hook failed")
        if self.probe:
            await self.probe(name)


def _key(lease: Lease, step: StepRecord) -> str:
    """The same for every attempt at a step, and never shared by two steps."""
    return f"{lease.run_id}:{step.seq}"
