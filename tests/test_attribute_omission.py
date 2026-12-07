from typing import Annotated, Any, Literal, TypedDict

import pytest

from haiway import Function, Missing, State, ValidationError, Validator, Verifier
from haiway._native import nstruct

type _Alias = int | Missing
type _Recursive = int | _Recursive | Missing | None


class _Plain(State):
    value: int


class _Validating(State):
    value: int

    @classmethod
    def validate(cls, value: Any) -> _Validating:
        return cls(value=1)


class _Validated:
    @classmethod
    def validate(cls, value: Any) -> _Validated:
        return cls()


class _Holder(State):
    anything: Any
    anything_object: object
    missing: Missing
    optional: int | Missing
    nullable: int | None
    alias: _Alias
    recursive: _Recursive
    literal: Literal[1, 2]
    literal_missing: Literal[1, Missing]
    plain: _Plain
    plain_optional: _Plain | Missing
    validating: _Validating
    validating_optional: _Validating | Missing
    validated: _Validated
    validated_optional: _Validated | Missing
    sequence: tuple[int, ...]
    validator: Annotated[int | Missing, Validator(lambda value: value)]
    verifier: Annotated[int | Missing, Verifier(lambda value: value)]
    verified_alias: Annotated[_Alias, Verifier(lambda value: value)]
    validated_any: Annotated[Any, Validator(lambda value: value)]
    verified_any: Annotated[Any, Verifier(lambda value: value)]


OMITTABLE: frozenset[str] = frozenset(
    (
        "anything",
        "anything_object",
        "missing",
        "optional",
        "alias",
        "recursive",
        "literal_missing",
        "validator",
        "verifier",
        "verified_alias",
        "plain_optional",
        "validating_optional",
        "validated_optional",
    )
)


@pytest.mark.parametrize("name", tuple(_Holder.__ANNOTATED__), ids=str)
def test_an_attribute_is_omittable_when_its_spec_accepts_missing(name: str) -> None:
    field = next(field for field in _Holder.__FIELDS__ if field.name == name)

    assert field.required is (name not in OMITTABLE)
    assert nstruct.accepts_missing(field.spec) is (name in OMITTABLE)


class _Described(State):
    literal: Literal[1, 2]
    literal_missing: Literal[1, 2, Missing]
    optional: int | Missing
    nullable: int | None
    required: int


class _Specified(State):
    literal: Literal[1, 2]
    literal_missing: Literal[1, 2, Missing]
    optional: int | Missing
    nullable: int | None
    required: int


def test_the_signature_follows_the_spec() -> None:
    required: set[str] = {
        name
        for name, parameter in _Described.__signature__.parameters.items()
        if parameter.default is parameter.empty
    }

    assert required == {"literal", "nullable", "required"}


def test_the_schema_follows_the_spec() -> None:
    specification: Any = _Specified.__SPECIFICATION__

    assert set(specification["required"]) == {"literal", "nullable", "required"}
    assert specification["properties"]["literal_missing"] == {"type": "integer", "enum": [1, 2]}


def _positive(value: int) -> int:
    if value <= 0:
        raise ValueError("not positive")

    return value


def _checked(seen: list[Any]) -> Any:
    def verify(value: int) -> int:
        seen.append(value)
        return _positive(value)

    return verify


def _coerced(seen: list[Any]) -> Any:
    def coerce(value: Any) -> Any:
        seen.append(value)
        return int(value)

    return coerce


def test_an_optional_attribute_with_a_verifier_defaults_to_missing() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[int | Missing, Verifier(_checked(seen))] = Missing

    assert Config().max_turns is Missing
    assert Config(max_turns=Missing).max_turns is Missing
    assert seen == []
    assert Config(max_turns=5).max_turns == 5
    assert seen == [5]
    with pytest.raises(ValidationError):
        Config(max_turns=0)


def test_an_optional_attribute_with_a_verifier_may_be_left_out_without_a_default() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[int | Missing, Verifier(_checked(seen))]

    assert Config().max_turns is Missing
    assert seen == []


def test_an_attribute_with_a_validator_skips_missing_only() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[int | Missing, Validator(_coerced(seen))] = Missing

    assert Config().max_turns is Missing
    assert Config(max_turns=Missing).max_turns is Missing
    assert seen == []
    assert Config(max_turns="7").max_turns == 7
    assert seen == ["7"]


def test_a_validator_and_a_verifier_both_skip_missing() -> None:
    validated: list[Any] = []
    verified: list[Any] = []

    class Config(State):
        max_turns: Annotated[
            int | Missing,
            Validator(_coerced(validated)),
            Verifier(_checked(verified)),
        ] = Missing

    assert Config().max_turns is Missing
    assert Config(max_turns=Missing).max_turns is Missing
    assert (validated, verified) == ([], [])
    assert Config(max_turns="3").max_turns == 3
    assert (validated, verified) == (["3"], [3])


def test_an_alias_of_a_union_with_missing_is_accepted_under_a_verifier() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[_Alias, Verifier(_checked(seen))] = Missing

    assert Config().max_turns is Missing
    assert seen == []
    assert Config(max_turns=2).max_turns == 2


def test_the_schema_of_an_optional_attribute_is_the_same_with_a_verifier() -> None:
    class Checked(State):
        max_turns: Annotated[int | Missing, Verifier(_positive)] = Missing

    class Plain(State):
        max_turns: int | Missing = Missing

    assert Checked.__SPECIFICATION__["properties"] == Plain.__SPECIFICATION__["properties"]
    assert Checked.__SPECIFICATION__.get("required") == Plain.__SPECIFICATION__.get("required")


def test_a_default_of_missing_is_refused_without_missing_in_the_union() -> None:
    with pytest.raises(TypeError, match="defaults to Missing"):

        class Verified(State):
            value: Annotated[int, Verifier(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Validated(State):
            value: Annotated[int, Validator(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Anything(State):
            value: Annotated[Any, Verifier(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Nullable(State):
            value: Annotated[int | None, Verifier(_positive)] = Missing


def test_a_none_default_runs_the_verifier_like_any_value() -> None:
    seen: list[Any] = []

    def verify(value: Any) -> Any:
        seen.append(value)
        return value

    class Config(State):
        value: Annotated[int | None, Verifier(verify)] = None

    assert Config().value is None
    assert None in seen


class _Keys(TypedDict):
    value: Annotated[int | Missing, Verifier(_positive)]


class _Keyed(State):
    keys: _Keys


def test_a_typed_dict_key_accepts_an_explicit_missing_under_a_verifier() -> None:
    assert _Keyed(keys={"value": Missing}).keys["value"] is Missing
    assert _Keyed(keys={"value": 2}).keys["value"] == 2
    with pytest.raises(ValidationError):
        _Keyed(keys={"value": -1})


def test_a_function_parameter_accepts_missing_under_a_verifier() -> None:
    seen: list[Any] = []

    def run(
        turns: Annotated[int | Missing, Verifier(_checked(seen))] = Missing,
    ) -> Any:
        return turns

    function: Any = Function(run)

    assert function() is Missing
    assert function(turns=Missing) is Missing
    assert seen == []
    assert function(turns=4) == 4
    assert seen == [4]
    with pytest.raises(ValidationError):
        function(turns=0)
