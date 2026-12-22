from collections.abc import Sequence
from typing import Any

from haiway import (
    AttributeRequirement,
    RequirementAnd,
    RequirementCondition,
    RequirementContainedIn,
    RequirementContains,
    RequirementContainsAny,
    RequirementEqual,
    RequirementNotEqual,
    RequirementOr,
    RequirementTextMatch,
    State,
)


class Example(State):
    x: int
    ys: Sequence[int]


def described(condition: RequirementCondition[Any]) -> str:
    # what a translation into another form looks like - a match with no catch-all case,
    # which pyright strict (reportMatchNotExhaustive) proves exhaustive
    text: str
    match condition:
        case RequirementEqual(path=path, value=value):
            text = f"{path.serialized_components} == {value}"

        case RequirementNotEqual(path=path, value=value):
            text = f"{path.serialized_components} != {value}"

        case RequirementTextMatch(path=path, value=value):
            text = f"{path.serialized_components} ~ {value}"

        case RequirementContains(path=path, value=value):
            text = f"{value} in {path.serialized_components}"

        case RequirementContainsAny(path=path, values=values):
            text = f"any {values} in {path.serialized_components}"

        case RequirementContainedIn(path=path, values=values):
            text = f"{path.serialized_components} in {values}"

        case RequirementAnd(left=left, right=right):
            text = f"({described(left.condition)} and {described(right.condition)})"

        case RequirementOr(left=left, right=right):
            text = f"({described(left.condition)} or {described(right.condition)})"

    return text


def test_conditions_translate_through_an_exhaustive_match() -> None:
    requirement: AttributeRequirement[Example] = AttributeRequirement[Example].contained_in(
        (1, 2),
        Example._.x,
    ) | (
        AttributeRequirement[Example].equal(1, Example._.x)
        & AttributeRequirement[Example].contains_any((2,), Example._.ys)
    )
    assert described(requirement.condition) == (
        "(('x',) in (1, 2) or (('x',) == 1 and any (2,) in ('ys',)))"
    )
