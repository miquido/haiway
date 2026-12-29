from collections.abc import Sequence
from typing import Any

import pytest

from haiway import (
    AttributePath,
    AttributeRequirement,
    RequirementAnd,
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


class TextExample(State):
    text: str


example = Example(x=1, ys=[1, 2, 3])
text_example = TextExample(text="Alpha beta, gamma - delta.")


def test_equal_requirement() -> None:
    path = Example._.x
    req = AttributeRequirement.equal(1, path)
    assert isinstance(req.condition, RequirementEqual)
    assert req.condition.path is path
    assert req.condition.value == 1
    assert req.check(example)
    assert req.check(example, raise_exception=False)
    with pytest.raises(ValueError):
        req.check(Example(x=2, ys=[1, 2, 3]))
    assert not req.check(Example(x=2, ys=[1, 2, 3]), raise_exception=False)


def test_not_equal_requirement() -> None:
    path = Example._.x
    req = AttributeRequirement.not_equal(1, path)
    assert isinstance(req.condition, RequirementNotEqual)
    assert req.condition.path is path
    assert req.condition.value == 1
    assert req.check(Example(x=2, ys=[1, 2, 3]))
    assert req.check(Example(x=2, ys=[1, 2, 3]), raise_exception=False)
    with pytest.raises(ValueError):
        req.check(example)
    assert not req.check(example, raise_exception=False)


def test_contains_requirement() -> None:
    path = Example._.ys
    req = AttributeRequirement.contains(2, path)
    assert isinstance(req.condition, RequirementContains)
    assert req.condition.path is path
    assert req.condition.value == 2
    assert req.check(example)
    assert req.check(example, raise_exception=False)
    with pytest.raises(ValueError):
        req.check(Example(x=1, ys=[3, 4]))
    assert not req.check(Example(x=1, ys=[3, 4]), raise_exception=False)


def test_contains_any_requirement() -> None:
    path = Example._.ys
    req = AttributeRequirement[Example].contains_any([2, 4], path)
    assert isinstance(req.condition, RequirementContainsAny)
    assert req.condition.path is path
    assert req.condition.values == [2, 4]
    assert req.check(example)
    assert req.check(example, raise_exception=False)
    with pytest.raises(ValueError):
        req.check(Example(x=1, ys=[5, 6]))
    assert not req.check(Example(x=1, ys=[5, 6]), raise_exception=False)


def test_contained_in_requirement() -> None:
    path = Example._.x
    req = AttributeRequirement.contained_in([1, 2], path)
    # the path and the values are kept as they are by every other condition, never swapped
    assert isinstance(req.condition, RequirementContainedIn)
    assert req.condition.path is path
    assert req.condition.values == [1, 2]
    assert req.check(example)
    assert req.check(example, raise_exception=False)
    with pytest.raises(ValueError):
        req.check(Example(x=3, ys=[1, 2, 3]))
    assert not req.check(Example(x=3, ys=[1, 2, 3]), raise_exception=False)


def test_text_match_handles_punctuation() -> None:
    path = TextExample._.text
    req = AttributeRequirement.text_match("beta gamma", path)
    assert req.check(text_example)
    assert req.check(text_example, raise_exception=False)


def test_text_match_reports_missing_tokens_consistently() -> None:
    path = TextExample._.text
    req = AttributeRequirement.text_match("gamma epsilon", path)
    with pytest.raises(ValueError, match=r"Missing tokens: .*epsilon.*"):
        req.check(text_example)


def test_logical_and_or_requirements() -> None:
    path_x = Example._.x
    path_ys = Example._.ys
    req1 = AttributeRequirement.equal(1, path_x)
    req2 = AttributeRequirement.contains(2, path_ys)
    and_req = req1 & req2
    assert isinstance(and_req.condition, RequirementAnd)
    assert and_req.condition.left is req1
    assert and_req.condition.right is req2
    assert and_req.check(example)
    with pytest.raises(ValueError):
        and_req.check(Example(x=1, ys=[3, 4]))
    or_req = req1 | req2
    assert isinstance(or_req.condition, RequirementOr)
    assert or_req.condition.left is req1
    assert or_req.condition.right is req2
    assert or_req.check(Example(x=1, ys=[3, 4]))
    assert or_req.check(Example(x=2, ys=[1, 2]))
    with pytest.raises(ValueError):
        or_req.check(Example(x=2, ys=[3, 4]))


class Inner(State):
    value: int


class OptionalExample(State):
    inner: Inner | None
    x: int


def test_or_requirement_tries_the_right_side_when_the_left_path_meets_no_subject() -> None:
    # the path of the left side can't go through None - a failed alternative, as for
    # `check` and `filter`, not a failure of the whole requirement
    req = AttributeRequirement.equal(1, OptionalExample._.inner.value) | AttributeRequirement.equal(  # ty: ignore[missing-union-attribute]
        2, OptionalExample._.x
    )
    assert req.check(OptionalExample(inner=None, x=2))
    assert req.filter([OptionalExample(inner=None, x=2), OptionalExample(inner=None, x=3)]) == [
        OptionalExample(inner=None, x=2)
    ]
    # the right side failing too reports its own failure
    with pytest.raises(ValueError):
        req.check(OptionalExample(inner=None, x=3))


def test_filter() -> None:
    path_x = Example._.x
    req = AttributeRequirement.equal(1, path_x)
    values = [
        example,
        Example(x=2, ys=[1, 2, 3]),
        Example(x=1, ys=[4, 5]),
    ]
    assert req.filter(values) == [example, Example(x=1, ys=[4, 5])]


def test_immutability() -> None:
    path: AttributePath[Example, int] = Example._.x  # ty: ignore[invalid-assignment]
    req = AttributeRequirement.equal(1, path)
    with pytest.raises(AttributeError):
        req.condition = req.condition  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError):
        del req.condition  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError):
        req.condition.path = path  # ty: ignore[invalid-assignment]


def test_text_match_requirement_holds_its_term() -> None:
    path = TextExample._.text
    req = AttributeRequirement.text_match("beta", path)
    assert isinstance(req.condition, RequirementTextMatch)
    assert req.condition.path is path
    assert req.condition.value == "beta"


@pytest.mark.parametrize(
    ("requirement", "text"),
    (
        (AttributeRequirement.equal(1, Example._.x), "x equal 1"),
        (AttributeRequirement.not_equal(1, Example._.x), "x not_equal 1"),
        (AttributeRequirement.text_match("a b", TextExample._.text), "text text_match a b"),
        (AttributeRequirement.contains(1, Example._.ys), "ys contains 1"),
        (AttributeRequirement.contains_any([1], Example._.ys), "ys contains_any [1]"),
        (AttributeRequirement.contained_in([1], Example._.x), "[1] contained_in x"),
        (
            AttributeRequirement.equal(1, Example._.x) & AttributeRequirement.equal(2, Example._.x),
            "(x equal 1 and x equal 2)",
        ),
        (
            AttributeRequirement.equal(1, Example._.x) | AttributeRequirement.equal(2, Example._.x),
            "(x equal 1 or x equal 2)",
        ),
    ),
)
def test_requirement_text_is_kept(requirement: AttributeRequirement[Any], text: str) -> None:
    assert str(requirement) == text
