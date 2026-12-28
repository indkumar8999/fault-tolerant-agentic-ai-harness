import pytest
from pydantic import ValidationError

from agent_harness.policy import Action, Check, ToolPolicy, decide_recovery

CHECKABLE = ToolPolicy(recovery="checkable", key_argument="key", check_tool="status", max_tries=2)


@pytest.mark.parametrize(
    ("recovery", "tries", "expected"),
    [
        ("read_only", 1, Action.RETRY),
        ("read_only", 2, Action.GIVE_UP),
        ("idempotent", 1, Action.RETRY),
        ("idempotent", 2, Action.PAUSE),
        ("unsafe", 1, Action.PAUSE),
    ],
)
def test_recovery_without_a_check(recovery, tries, expected):
    assert decide_recovery(ToolPolicy(recovery=recovery, max_tries=2), tries) is expected


@pytest.mark.parametrize(
    ("check", "tries", "may_still_land", "expected"),
    [
        (None, 1, False, Action.CHECK),
        (Check.DONE, 1, True, Action.USE_CHECKED_RESULT),
        (Check.UNCLEAR, 1, False, Action.CHECK_LATER),
        (Check.NOT_FOUND, 1, True, Action.CHECK_LATER),
        (Check.NOT_FOUND, 1, False, Action.RETRY),
        (Check.NOT_FOUND, 2, False, Action.PAUSE),
    ],
)
def test_recovery_with_a_check(check, tries, may_still_land, expected):
    action = decide_recovery(CHECKABLE, tries, check, may_still_land=may_still_land)
    assert action is expected


def test_tools_are_unsafe_by_default():
    assert ToolPolicy().recovery == "unsafe"


def test_checkable_needs_a_way_to_check():
    with pytest.raises(ValidationError):
        ToolPolicy(recovery="checkable")
