"""HTTP API for submitting, inspecting, approving and cancelling runs.

It only reads and changes saved state. Workers do the work, so a request never waits for an agent.
Every route needs the token, except /health and the docs pages, which hold no run data.
"""

from __future__ import annotations

import secrets
from collections.abc import Collection
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from .models import RunStatus, StepStatus
from .store import InvalidRunState, NotFound, RequestKeyConflict, Store

bearer = HTTPBearer(auto_error=False)


class NewRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str
    input: Any
    max_steps: int = Field(default=50, ge=1, le=1000)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=2000)  # the agent sees it on a rejection


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["succeeded", "failed", "retry"]
    value: Any = None


class Run(BaseModel):
    id: UUID
    agent: str
    status: RunStatus
    reason: str | None
    result: Any
    created_at: datetime
    updated_at: datetime


class Approval(BaseModel):
    id: UUID
    run_id: UUID
    seq: int
    tool: str
    arguments: dict[str, Any]
    created_at: datetime


class RunDetail(Run):
    input: Any
    approval: Approval | None  # the call waiting for an answer, if there is one


class Attempt(BaseModel):
    attempt: int
    status: str
    started_at: datetime
    finished_at: datetime | None


class Step(BaseModel):
    seq: int
    tool: str
    arguments: dict[str, Any]
    status: StepStatus
    approval: str | None
    outcome: Any
    attempts: list[Attempt]


class Compaction(BaseModel):
    upto_seq: int
    made_at_seq: int
    strategy: str
    summary: str | None
    tokens: int


def create_app(store: Store, *, agents: Collection[str], token: str) -> FastAPI:
    """`agents` are the names workers know. A run for any other would wait forever."""
    if not token:
        raise ValueError("the API needs a token")

    def authorise(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        sent = credentials.credentials if credentials else ""
        if not secrets.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(401, "missing or wrong token", {"WWW-Authenticate": "Bearer"})

    app = FastAPI(title="Agent harness")
    secured = {"dependencies": [Depends(authorise)]}

    @app.exception_handler(NotFound)
    async def not_found(_: Request, error: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 404)

    @app.exception_handler(InvalidRunState)
    async def conflict(_: Request, error: InvalidRunState) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 409)

    async def detail(run_id: UUID) -> dict[str, Any]:
        run = await store.get_run(run_id)
        pending = await store.pending_approvals(run_id)
        return {**run, "approval": pending[0] if pending else None}

    @app.get("/health")
    async def health() -> dict[str, str]:
        try:
            await store.ping()
        except Exception as error:
            raise HTTPException(503, "database unavailable") from error
        return {"status": "ok"}

    @app.post("/runs", status_code=202, response_model=RunDetail, **secured)
    async def submit(
        run: NewRun, idempotency_key: Annotated[str | None, Header(max_length=200)] = None
    ) -> Any:
        """Queue a run. Send an Idempotency-Key header to make repeating the request safe."""
        if run.agent not in agents:
            raise HTTPException(422, f"unknown agent {run.agent!r}; choose from {sorted(agents)}")
        try:
            run_id = await store.submit(
                run.agent, run.input, request_key=idempotency_key, max_steps=run.max_steps
            )
        except RequestKeyConflict as error:
            raise HTTPException(409, "this key was used for a different run") from error
        return await detail(run_id)

    @app.get("/runs", response_model=list[Run], **secured)
    async def list_runs(
        status: RunStatus | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> Any:
        """The newest runs."""
        return await store.list_runs(status, limit)

    @app.get("/runs/{run_id}", response_model=RunDetail, **secured)
    async def get_run(run_id: UUID) -> Any:
        return await detail(run_id)

    @app.get("/runs/{run_id}/steps", response_model=list[Step], **secured)
    async def get_steps(run_id: UUID) -> Any:
        """Every decision and tool call so far."""
        await store.get_run(run_id)
        attempts = await store.attempts(run_id)
        return [
            {
                "seq": step.seq,
                "tool": step.tool,
                "arguments": step.arguments,
                "status": step.status,
                "approval": step.approval,
                "outcome": step.outcome,
                "attempts": [attempt for attempt in attempts if attempt["seq"] == step.seq],
            }
            for step in await store.history(run_id)
        ]

    @app.get("/runs/{run_id}/compactions", response_model=list[Compaction], **secured)
    async def get_compactions(run_id: UUID) -> Any:
        """When the history shown to the model was shortened, and what replaced it."""
        await store.get_run(run_id)
        return [asdict(record) for record in await store.compactions(run_id)]

    @app.get("/approvals", response_model=list[Approval], **secured)
    async def list_approvals() -> Any:
        """Every call that is waiting for a person."""
        return await store.pending_approvals()

    @app.post("/approvals/{approval_id}", response_model=RunDetail, **secured)
    async def decide(approval_id: UUID, answer: Decision) -> Any:
        """Approve or reject one exact call."""
        run_id = await store.decide_approval(
            approval_id, approve=answer.decision == "approve", note=answer.note
        )
        return await detail(run_id)

    @app.post("/runs/{run_id}/resolve", response_model=RunDetail, **secured)
    async def resolve(run_id: UUID, resolution: Resolution) -> Any:
        """Settle a call whose outcome is unclear, or restart a paused run."""
        await store.get_run(run_id)
        await store.resolve(run_id, resolution.action, resolution.value)
        return await detail(run_id)

    @app.post("/runs/{run_id}/cancel", response_model=RunDetail, **secured)
    async def cancel(run_id: UUID) -> Any:
        """Stop a run. If a worker holds it, it stops before the next step."""
        await store.get_run(run_id)
        await store.cancel(run_id)
        return await detail(run_id)

    return app
