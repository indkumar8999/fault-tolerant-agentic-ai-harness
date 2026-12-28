"""Types shared by the runtime and by the agents that plug into it."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol
from uuid import UUID


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepStatus(StrEnum):
    DECIDED = "decided"  # saved, and no attempt can have taken effect
    STARTED = "started"  # an attempt was announced and has no saved outcome
    UNKNOWN = "unknown"  # an attempt may or may not have taken effect
    SUCCEEDED = "succeeded"
    FAILED = "failed"

    @property
    def is_open(self) -> bool:
        return self not in (StepStatus.SUCCEEDED, StepStatus.FAILED)


@dataclass(frozen=True)
class ToolCall:
    """An agent's decision to call a tool."""

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # Anything the agent needs back, unchanged, to continue from this step. Must be JSON.
    agent_state: Any = None
    tokens: int = 0  # what this decision cost, for the run's token limit


@dataclass(frozen=True)
class Finish:
    """An agent's decision that the run is complete."""

    result: Any = None
    agent_state: Any = None  # the exact reply, for later turns of a conversation. Must be JSON.
    tokens: int = 0


@dataclass(frozen=True)
class StepRecord:
    seq: int
    tool: str
    arguments: dict[str, Any]
    status: StepStatus
    outcome: Any
    tries: int  # attempts since the decision, or since a human asked for a retry
    seconds_since_start: float | None  # age of the latest attempt, by the database clock
    agent_state: Any = None
    approval: str | None = None  # "pending", "approved", "rejected", or None if never asked
    tokens: int = 0
    history_changed: bool = False  # decided before the latest compaction


@dataclass(frozen=True)
class Message:
    """Something the user or the agent said."""

    role: Literal["user", "agent"]
    text: str
    agent_state: Any = None
    history_changed: bool = False


Entry = Message | StepRecord


@dataclass(frozen=True)
class ToolSpec:
    """A tool as an agent sees it."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class RunContext:
    """Everything an agent may use to choose the next step.

    `transcript` is what to show a model, in order: messages and steps, including earlier turns of
    the conversation. It is already compacted, and starts with a user message.
    """

    run_id: UUID
    input: Any
    history: tuple[StepRecord, ...]  # this run's visible steps
    tools: tuple[ToolSpec, ...] = ()
    transcript: tuple[Entry, ...] = ()
    summary: str | None = None  # already part of the transcript
    steps_taken: int = 0  # including hidden steps
    tokens_used: int = 0  # by this run, including hidden steps and the cost of compaction


class NeedsHuman(Exception):
    """Raised by an agent when trying again can't help. Pauses the run instead of failing it."""


class RetryLater(Exception):
    """Raised by an agent that was told to wait, for example by a rate limit.

    The wait is saved and holds no worker. It doesn't count as a failure.
    """

    def __init__(self, seconds: float, reason: str) -> None:
        super().__init__(reason)
        self.seconds = seconds


class Agent(Protocol):
    async def next_step(self, context: RunContext) -> ToolCall | Finish: ...


@dataclass(frozen=True)
class Turn:
    """A finished turn of a conversation."""

    run_id: UUID
    input: Any
    status: RunStatus
    result: Any
    reason: str | None
    reply_state: Any
    steps: tuple[StepRecord, ...]


class OutcomeKind(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # the tool answered with an error
    UNKNOWN = "unknown"  # sent, but no trustworthy answer
    NOT_SENT = "not_sent"  # never reached the tool


@dataclass(frozen=True)
class CallOutcome:
    kind: OutcomeKind
    value: Any = None


class LeaseLost(Exception):
    """Another worker may own the run, so this one must stop touching it."""


@dataclass
class Lease:
    run_id: UUID
    token: int
    agent: str
    input: Any
    max_steps: int
    crashes: int
    failures: int
    conversation_id: UUID | None
    turn: int | None
    deadline: float  # time.monotonic() value after which another worker may take over

    def ensure_live(self) -> None:
        if time.monotonic() >= self.deadline:
            raise LeaseLost(f"lease on run {self.run_id} expired")
