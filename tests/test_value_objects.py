from collections.abc import Callable
from typing import Any

import pytest

from haiway import (
    Alias,
    ComputedDefault,
    ConstantDefault,
    Default,
    Description,
    Missing,
    Sensitive,
    Specification,
)
from haiway.attributes.attribute import declared_default


def _objects() -> list[Any]:
    return [
        Alias("name"),
        Description("text"),
        Sensitive(),
        Specification({"type": "string"}),
        Missing,
    ]


@pytest.mark.parametrize("instance", _objects(), ids=lambda value: type(value).__name__)
def test_value_objects_reject_modification(instance: object) -> None:
    with pytest.raises(AttributeError):
        instance.attribute = 1  # ty: ignore[missing-attribute]

    with pytest.raises(AttributeError):
        del instance.attribute  # ty: ignore[missing-attribute]


@pytest.mark.parametrize(
    ("default", "field"),
    [
        (Default(1), "value"),
        (Default(factory=list), "factory"),
    ],
    ids=["constant", "computed"],
)
def test_defaults_refuse_modification_of_their_fields(default: object, field: str) -> None:
    declared: Any = getattr(default, field)

    with pytest.raises(AttributeError):
        setattr(default, field, declared)

    with pytest.raises(AttributeError):
        delattr(default, field)

    assert getattr(default, field) is declared


def test_sensitive_rejects_empty_redaction() -> None:
    with pytest.raises(ValueError):
        Sensitive(redaction="")


def test_missing_renders_by_name() -> None:
    assert str(Missing) == "Missing"
    assert repr(Missing) == "Missing"


def test_default_value_resolves_lazily_and_tells_its_variant() -> None:
    constant: Any = Default(5)
    factory: Any = Default(factory=list)
    unset: Any = Default(Missing)

    assert isinstance(constant, ConstantDefault)
    assert constant() == 5
    assert declared_default(constant) is constant
    assert isinstance(factory, ComputedDefault)
    assert factory() == []
    assert factory() is not factory()
    assert isinstance(unset, ConstantDefault)
    assert declared_default(unset) is None
    assert unset() is Missing


def test_default_helper_with_factory_builds_computed_default() -> None:
    marker: Any = Default(factory=lambda: 3)

    assert isinstance(marker, ComputedDefault)
    assert marker() == 3


@pytest.mark.parametrize(
    "making",
    [
        lambda: Alias(""),
        lambda: Specification({}),  # ty: ignore[invalid-argument-type]
    ],
    ids=[
        "empty alias",
        "empty specification",
    ],
)
def test_value_objects_reject_invalid_arguments(making: Callable[[], Any]) -> None:
    # raised rather than asserted - an optimized build would strip an assertion
    with pytest.raises(ValueError):
        making()
