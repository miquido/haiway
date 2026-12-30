from collections.abc import Iterable
from typing import Annotated, Any, Literal, TypedDict, override

import pytest

from haiway import Function, Missing, State, ValidationError, Validator, Verifier
from haiway._native import nstruct
from haiway.attributes.validation import Validating, Verifying
from tests.specifications import node_at, nodes_at

type _Alias = int | Missing
type _Recursive = int | _Recursive | Missing | None  # ty: ignore[cyclic-type-alias-definition]


class _Plain(State):
    value: int


class _Validating(State):
    value: int

    @override
    @classmethod
    def validate(cls, value: object) -> _Validating:
        return cls(value=1)


class _Validated:
    @classmethod
    def validate(cls, value: object) -> _Validated:
        return cls()


class _MissingMatchingMeta(type):
    @override
    def __instancecheck__(cls, instance: object) -> bool:
        return instance is Missing


class _Custom(metaclass=_MissingMatchingMeta):
    pass


class _Holder(State):
    anything: Any
    anything_object: object
    missing: Missing
    optional: int | Missing
    nullable: int | None
    alias: _Alias
    recursive: _Recursive
    literal: Literal[1, 2]
    literal_missing: Literal[1, Missing]  # ty: ignore[invalid-type-form]
    custom: _Custom | None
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
    verified_any_nullable: Annotated[Any | None, Verifier(lambda value: value)]
    verified_int_any: Annotated[int | Any, Verifier(lambda value: value)]
    verified_literal_missing: Annotated[Literal[1, Missing], Verifier(lambda value: value)]  # ty: ignore[invalid-type-form]
    verified_literals: Annotated[
        Literal[1] | Literal[Missing],  # ty: ignore[invalid-type-form]  # noqa: PYI030 - the spelling under test
        Verifier(lambda value: value),
    ]
    verified_custom: Annotated[_Custom | None, Verifier(lambda value: value)]


OMITTABLE: frozenset[str] = frozenset(
    (
        "anything",
        "anything_object",
        "missing",
        "optional",
        "alias",
        "recursive",
        "literal_missing",
        "custom",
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


@pytest.mark.parametrize(
    "annotation",
    (Any | None, int | Any, Literal[1, Missing], Literal[1] | Literal[Missing], _Custom | None),  # ty: ignore[invalid-type-form]  # noqa: PYI030 - the spelling under test
)
@pytest.mark.parametrize("source", ("explicit", "omitted", "mapping", "json"))
@pytest.mark.parametrize("reject", (False, True))
def test_missing_runs_the_verifier_without_an_explicit_missing_alternative(
    annotation: object,
    source: Literal["explicit", "omitted", "mapping", "json"],
    reject: bool,
) -> None:
    seen: list[Any] = []

    def verify(value: object) -> object:
        seen.append(value)
        if reject:
            raise ValueError("Missing refused by verifier")

        return value

    config: type[State] = type(
        "Checked",
        (State,),
        {"__annotations__": {"value": Annotated[annotation, Verifier(verify)]}},  # ty: ignore[invalid-type-form]
    )

    assert config.__FIELDS__[0].required

    def construct() -> State:
        match source:
            case "explicit":
                return config(value=Missing)
            case "omitted":
                return config()
            case "mapping":
                return config.from_mapping({})
            case "json":
                return config.from_json("{}")

    if reject:
        error = ValueError if source == "json" else ValidationError
        with pytest.raises(error, match="Missing refused by verifier"):
            construct()

    else:
        construct()

    assert seen == [Missing]


@pytest.mark.parametrize("source", ("explicit", "omitted", "mapping", "json"))
def test_a_validator_can_replace_missing_without_an_explicit_missing_alternative(
    source: Literal["explicit", "omitted", "mapping", "json"],
) -> None:
    validated: list[Any] = []
    verified: list[int] = []

    def validate(value: int | Missing) -> int:
        validated.append(value)
        return 7 if value is Missing else int(value)

    def verify(value: int) -> int:
        verified.append(value)
        return value

    class Config(State):
        value: Annotated[int, Validator(validate), Verifier(verify)]

    match source:
        case "explicit":
            result = Config(value=Missing)  # ty: ignore[invalid-argument-type]
        case "omitted":
            result = Config()  # ty: ignore[missing-argument]
        case "mapping":
            result = Config.from_mapping({})
        case "json":
            result = Config.from_json("{}")

    assert result.value == 7
    assert validated == [Missing]
    assert verified == [7]


class _Described(State):
    literal: Literal[1, 2]
    literal_missing: Literal[1, 2, Missing]  # ty: ignore[invalid-type-form]
    optional: int | Missing
    nullable: int | None
    required: int


class _Specified(State):
    literal: Literal[1, 2]
    literal_missing: Literal[1, 2, Missing]  # ty: ignore[invalid-type-form]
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
    specification = _Specified.__SPECIFICATION__

    assert set(nodes_at(specification, "required")) == {"literal", "nullable", "required"}
    assert node_at(specification, "properties", "literal_missing") == {
        "type": "integer",
        "enum": [1, 2],
    }


def _positive(value: int) -> int:
    if value <= 0:
        raise ValueError("not positive")

    return value


def _checked(seen: list[Any]) -> Verifying[int]:
    def verify(value: int) -> int:
        seen.append(value)
        return _positive(value)

    return verify


def _coerced(seen: list[Any]) -> Validating[int]:
    def coerce(value: int | str) -> int:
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

    assert Config().max_turns is Missing  # ty: ignore[missing-argument]
    assert seen == []


def test_an_attribute_with_a_validator_skips_missing_only() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[int | Missing, Validator(_coerced(seen))] = Missing

    assert Config().max_turns is Missing
    assert Config(max_turns=Missing).max_turns is Missing
    assert seen == []
    assert Config(max_turns="7").max_turns == 7  # ty: ignore[invalid-argument-type]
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
    assert Config(max_turns="3").max_turns == 3  # ty: ignore[invalid-argument-type]
    assert (validated, verified) == (["3"], [3])


def test_an_alias_of_a_union_with_missing_is_accepted_under_a_verifier() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[_Alias, Verifier(_checked(seen))] = Missing

    assert Config().max_turns is Missing
    assert seen == []
    assert Config(max_turns=2).max_turns == 2
    assert seen == [2]
    with pytest.raises(ValidationError):
        Config(max_turns=0)


def test_a_validator_mapping_to_missing_skips_the_verifier() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[
            int | Missing,
            Validator(lambda value: Missing if value == "none" else int(value)),
            Verifier(_checked(seen)),
        ] = Missing

    assert Config(max_turns="none").max_turns is Missing  # ty: ignore[invalid-argument-type]
    assert seen == []
    assert Config(max_turns="5").max_turns == 5  # ty: ignore[invalid-argument-type]
    assert seen == [5]


def test_an_empty_input_gives_missing_without_the_verifier() -> None:
    seen: list[Any] = []

    class Config(State):
        max_turns: Annotated[int | Missing, Verifier(_checked(seen))] = Missing

    assert Config.from_json("{}").max_turns is Missing
    assert Config.from_mapping({}).max_turns is Missing
    assert seen == []


def test_the_schema_of_an_optional_attribute_is_the_same_with_a_verifier() -> None:
    class Checked(State):
        max_turns: Annotated[int | Missing, Verifier(_positive)] = Missing

    class Plain(State):
        max_turns: int | Missing = Missing

    assert node_at(Checked.__SPECIFICATION__, "properties") == node_at(
        Plain.__SPECIFICATION__, "properties"
    )
    assert Checked.__SPECIFICATION__.get("required") == Plain.__SPECIFICATION__.get("required")


def test_a_default_of_missing_is_refused_without_missing_in_the_union() -> None:
    with pytest.raises(TypeError, match="defaults to Missing"):

        class Verified(State):
            value: Annotated[int, Verifier(_positive)] = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Validated(State):
            value: Annotated[int, Validator(_positive)] = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Anything(State):
            value: Annotated[Any, Verifier(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class Nullable(State):
            value: Annotated[int | None, Verifier(_positive)] = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match="defaults to Missing"):

        class NullableAnything(State):
            value: Annotated[Any | None, Verifier(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class AnythingAlternative(State):
            value: Annotated[int | Any, Verifier(_positive)] = Missing

    with pytest.raises(TypeError, match="defaults to Missing"):

        class LiteralWithMissing(State):
            value: Annotated[Literal[1, Missing], Verifier(_positive)] = Missing  # ty: ignore[invalid-type-form]

    with pytest.raises(TypeError, match="defaults to Missing"):

        class LiteralAlternatives(State):
            value: Annotated[Literal[1] | Literal[Missing], Verifier(_positive)] = Missing  # ty: ignore[invalid-type-form]  # noqa: PYI030 - the spelling under test

    with pytest.raises(TypeError, match="defaults to Missing"):

        class NullableCustom(State):
            value: Annotated[_Custom | None, Verifier(_positive)] = Missing  # ty: ignore[invalid-assignment]


def test_the_hint_of_a_refused_default_names_the_place_of_missing() -> None:
    with pytest.raises(TypeError, match=r"inside `Annotated` when present"):

        class Verified(State):
            value: Annotated[int, Verifier(_positive)] = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match=r"add `\| Missing` to its type"):

        class Plain(State):
            value: int = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match=r"inside `Annotated` when present"):

        class Validated(State):
            value: Annotated[int, Validator(_positive)] = Missing  # ty: ignore[invalid-assignment]

    with pytest.raises(TypeError, match=r"add `\| Missing` to its type"):

        class PlainIterable(State):
            value: Iterable[int] = Missing  # ty: ignore[invalid-assignment]


def test_a_none_default_runs_the_verifier_like_any_value() -> None:
    seen: list[Any] = []

    def verify(value: object) -> object:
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
    ) -> Any:  # noqa: ANN401 - the signature under test
        return turns

    function: Any = Function(run)

    assert function() is Missing
    assert function(turns=Missing) is Missing
    assert seen == []
    assert function(turns=4) == 4
    assert seen == [4]
    with pytest.raises(ValidationError):
        function(turns=0)
