"""Per-tool recovery policy, and the decision made when an outcome is unknown."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Recovery(StrEnum):
    READ_ONLY = "read_only"
    IDEMPOTENT = "idempotent"
    CHECKABLE = "checkable"
    UNSAFE = "unsafe"


class ToolPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    recovery: Recovery = Recovery.UNSAFE
    requires_approval: bool = False  # ask a person before the first attempt
    timeout_seconds: float = Field(default=30, gt=0)
    max_tries: int = Field(default=4, ge=1)
    key_argument: str | None = None  # tool argument that receives the idempotency key
    check_tool: str | None = None  # read-only tool that reports what happened to a key
    check_argument: str = "operation_key"
    settle_seconds: float = Field(default=5, ge=0)  # longest a timed-out call may still land

    @model_validator(mode="after")
    def _checkable_is_complete(self) -> ToolPolicy:
        if self.recovery is Recovery.CHECKABLE and not (self.check_tool and self.key_argument):
            raise ValueError("a checkable tool needs both check_tool and key_argument")
        return self


def visible_schema(schema: dict[str, Any], policy: ToolPolicy) -> dict[str, Any]:
    """A tool's input schema without the key argument, which only the runtime may fill in."""
    hidden = policy.key_argument
    if hidden is None:
        return schema
    properties = {name: s for name, s in schema.get("properties", {}).items() if name != hidden}
    required = [name for name in schema.get("required", []) if name != hidden]
    return {**schema, "properties": properties, "required": required}


class Check(StrEnum):
    DONE = "done"
    NOT_FOUND = "not_found"
    UNCLEAR = "unclear"


class Action(StrEnum):
    RETRY = "retry"
    CHECK = "check"
    CHECK_LATER = "check_later"
    USE_CHECKED_RESULT = "use_checked_result"
    GIVE_UP = "give_up"  # report a failure to the agent; nothing can have changed
    PAUSE = "pause"


def decide_recovery(
    policy: ToolPolicy,
    tries: int,
    check: Check | None = None,
    *,
    may_still_land: bool = False,
) -> Action:
    """Choose what to do about a call that may or may not have taken effect.

    `may_still_land` means the earlier call could still be on its way to the tool.
    """
    can_retry = tries < policy.max_tries
    match policy.recovery:
        case Recovery.READ_ONLY:
            return Action.RETRY if can_retry else Action.GIVE_UP
        case Recovery.IDEMPOTENT:
            return Action.RETRY if can_retry else Action.PAUSE
        case Recovery.CHECKABLE:
            if check is None:
                return Action.CHECK
            if check is Check.DONE:
                return Action.USE_CHECKED_RESULT
            if check is Check.UNCLEAR:
                return Action.CHECK_LATER
            if may_still_land:  # so "not found" proves nothing yet
                return Action.CHECK_LATER
            return Action.RETRY if can_retry else Action.PAUSE
        case _:
            return Action.PAUSE
