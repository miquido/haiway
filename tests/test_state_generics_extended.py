import json
from collections.abc import Callable, Mapping, Sequence, Set
from datetime import date, datetime
from typing import (
    Annotated,
    Any,
    Concatenate,
    Generic,
    Literal,
    NotRequired,
    Required,
    TypedDict,
    TypeVar,
    Unpack,
)

import pytest

from haiway import Alias, Description, Sensitive, State, Validator, Verifier

# the package binds a function by that name, so the module is imported by its path
from haiway.attributes import annotations
from haiway.attributes.generics import (
    VariancesCell,
    argument_variances,
    bind_type_arguments,
    parameter_variances,
)
from haiway.attributes.validation import ValidationError


class Animal: ...


class Dog(Animal): ...


# PEP 696 - defaults of type parameters


class Pair[A, B = str](State):
    first: A
    second: B


def test_defaulted_parameter_may_be_left_out() -> None:
    assert Pair[int] is Pair[int, str]
    assert Pair[int].__args__ == (int, str)
    assert Pair[int](first=1, second="x").second == "x"


def test_default_is_validated_like_the_argument_it_stands_for() -> None:
    with pytest.raises(ValidationError):
        Pair[int](first=1, second=2.5)  # pyright: ignore[reportArgumentType]


def test_default_does_not_make_a_required_parameter_optional() -> None:
    with pytest.raises(TypeError, match="takes 2 type arguments"):
        Pair[()]  # pyright: ignore[reportInvalidTypeArguments]


def test_too_many_arguments_are_refused_with_defaults_declared() -> None:
    with pytest.raises(TypeError, match="takes 2 type arguments, 3 given"):
        Pair[int, str, bytes]  # pyright: ignore[reportInvalidTypeArguments]


def test_default_respects_the_bound() -> None:
    class Bounded[T: Animal = Dog](State):
        value: T

    assert Bounded[Dog].__args__ == (Dog,)

    with pytest.raises(TypeError, match="bound to"):
        Bounded[int]  # pyright: ignore[reportInvalidTypeArguments]


# bounds and constraints relate types as validation does - a bool is no int and a datetime
# no date to an annotation, though both are subclasses to the language


class IntegerBound[T: int](State):
    value: T


class IntegerOrTextConstraint[T: (int, str)](State):
    value: T


class DateBound[T: date](State):
    value: T


class BoolBound[T: bool](State):
    value: T


@pytest.mark.parametrize(
    ("specializing", "refusal"),
    [
        (lambda: IntegerBound[bool], "with 'bool' - 'T' is bound to 'int'"),
        (lambda: IntegerBound[Literal[True]], "is bound to 'int'"),
        (lambda: IntegerBound[int | bool], "is bound to 'int'"),
        (lambda: IntegerOrTextConstraint[bool], "with 'bool' - 'T' is constrained to 'int', 'str'"),
        (lambda: DateBound[datetime], "with 'datetime' - 'T' is bound to 'date'"),
    ],
    ids=["bool", "true literal", "union with bool", "constraint", "datetime"],
)
def test_bounds_refuse_what_validation_refuses(
    specializing: Callable[[], Any],
    refusal: str,
) -> None:
    with pytest.raises(TypeError, match=refusal):
        specializing()


def test_bounds_accept_what_validation_accepts() -> None:
    assert IntegerBound[int](value=1).value == 1
    assert IntegerBound[Literal[1]](value=1).value == 1
    assert IntegerOrTextConstraint[str](value="a").value == "a"
    assert DateBound[date](value=date(2026, 1, 1)).value == date(2026, 1, 1)
    assert BoolBound[bool](value=True).value is True
    assert BoolBound[Literal[True]](value=True).value is True


# PEP 646 - variadic parameters


class Row[*Ts](State):
    cells: tuple[*Ts]


def test_variadic_parameter_binds_the_arguments_in_order() -> None:
    row = Row[int, str](cells=(1, "a"))

    assert row.cells == (1, "a")
    assert Row[int, str].__args__ == (int, str)
    assert Row[int, str] is Row[int, str]
    assert Row[int, str] is not Row[str, int]


def test_variadic_parameter_validates_each_position() -> None:
    with pytest.raises(ValidationError):
        Row[int, str](cells=("a", 1))  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError):
        Row[int, str](cells=(1,))  # pyright: ignore[reportArgumentType]


def test_variadic_parameter_accepts_no_arguments() -> None:
    assert Row[()](cells=()).cells == ()


def test_unspecialized_variadic_class_takes_a_tuple_of_anything() -> None:
    assert Row(cells=(1, "a", None)).cells == (1, "a", None)


def test_variadic_parameter_next_to_others() -> None:
    class Mixed[Head, *Tail](State):
        head: Head
        tail: tuple[*Tail]

    value = Mixed[int, str, bytes](head=1, tail=("a", b"b"))

    assert value.tail == ("a", b"b")
    assert Mixed[int].__args__ == (int,)
    assert Mixed[int](head=1, tail=()).tail == ()

    with pytest.raises(TypeError, match="at least 1"):
        Mixed[()]  # pyright: ignore[reportInvalidTypeArguments]


def test_variadic_variants_follow_the_subclass_relation_per_position() -> None:
    assert issubclass(Row[Dog, int], Row[Animal, int])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Row[Animal, int], Row[Dog, int])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Row[Dog], Row[Animal, int])  # pyright: ignore[reportArgumentType]


def test_variadic_variant_serializes_and_reads_back() -> None:
    row = Row[int, str](cells=(1, "a"))
    encoded = row.to_json()

    assert json.loads(encoded) == {"cells": [1, "a"]}
    assert Row[int, str].from_json(encoded) == row
    assert Row[int, str].json_schema() != Row[str, int].json_schema()


# PEP 612 - parameter specifications


class Handler[**P, R](State):
    call: Callable[P, R]


def test_parameter_specification_is_the_same_variant_however_it_is_spelled() -> None:
    assert Handler[[int, str], bool] is Handler[[int, str], bool]
    assert Handler[[int], bool] is not Handler[[str], bool]
    assert Handler[..., bool] is Handler[..., bool]


def test_parameter_specification_variant_holds_a_callable() -> None:
    handler = Handler[[int], bool](call=lambda value: value > 0)

    assert handler.call(1) is True
    assert handler == Handler[[int], bool](call=handler.call)


def test_parameter_specification_refuses_what_is_not_a_signature() -> None:
    with pytest.raises(TypeError, match="ParamSpec"):
        Handler[int, bool]  # pyright: ignore[reportInvalidTypeArguments]


# declared and inferred variance

Contra_contra = TypeVar("Contra_contra", contravariant=True)
Co_co = TypeVar("Co_co", covariant=True)


# declared the old way - a variance can only be spelled out there
class Sink(State, Generic[Contra_contra]):  # noqa: UP046
    put: Callable[[Contra_contra], None]


class Source(State, Generic[Co_co]):  # noqa: UP046
    value: Co_co


def test_declared_contravariance_reverses_the_relation() -> None:
    assert issubclass(Sink[Animal], Sink[Dog])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Sink[Dog], Sink[Animal])  # pyright: ignore[reportArgumentType]


def test_declared_covariance_follows_the_arguments() -> None:
    assert issubclass(Source[Dog], Source[Animal])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Source[Animal], Source[Dog])  # pyright: ignore[reportArgumentType]


def test_inferred_variance_follows_where_the_parameter_is_used() -> None:
    class Producer[T](State):
        make: Callable[[], T]

    class Consumer[T](State):
        take: Callable[[T], None]

    class Both[T](State):
        make: Callable[[], T]
        take: Callable[[T], None]

    assert issubclass(Producer[Dog], Producer[Animal])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Producer[Animal], Producer[Dog])  # pyright: ignore[reportArgumentType]

    assert issubclass(Consumer[Animal], Consumer[Dog])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Consumer[Dog], Consumer[Animal])  # pyright: ignore[reportArgumentType]

    assert not issubclass(Both[Dog], Both[Animal])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Both[Animal], Both[Dog])  # pyright: ignore[reportArgumentType]
    assert issubclass(Both[Dog], Both[Dog])  # pyright: ignore[reportArgumentType]


def test_inferred_variance_of_a_plain_attribute_is_covariant() -> None:
    class Plain[T](State):
        value: T
        many: tuple[T, ...]

    assert issubclass(Plain[Dog], Plain[Animal])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Plain[Animal], Plain[Dog])  # pyright: ignore[reportArgumentType]


def test_variance_decides_where_a_variant_is_accepted_as_an_attribute() -> None:
    class Holder(State):
        sink: Sink[Dog]  # pyright: ignore[reportInvalidTypeArguments]

    wide: Any = Sink[Animal](put=lambda _: None)  # pyright: ignore[reportInvalidTypeArguments]
    narrow: Any = Sink[Dog](put=lambda _: None)  # pyright: ignore[reportInvalidTypeArguments]

    assert Holder(sink=wide).sink is wide

    class Strict(State):
        sink: Sink[Animal]  # pyright: ignore[reportInvalidTypeArguments]

    assert Strict(sink=wide).sink is wide

    with pytest.raises(ValidationError):
        Strict(sink=narrow)


# parameters left open


def test_open_parameters_make_an_alias_rather_than_a_variant() -> None:
    class Outer[T](State):
        inner: Row[T, int]  # pyright: ignore[reportInvalidTypeArguments]

    value = Outer[str](inner=Row[str, int](cells=("a", 1)))  # pyright: ignore[reportArgumentType]

    assert value.inner.cells == ("a", 1)


# defaults written in terms of other parameters, parameters given to nested generics


def test_default_may_refer_to_an_earlier_parameter() -> None:
    class Twin[A, B = A](State):
        first: A
        second: B

    assert Twin[int] is Twin[int, int]
    assert Twin[int](first=1, second=2).second == 2

    with pytest.raises(ValidationError):
        Twin[int](first=1, second="x")  # pyright: ignore[reportArgumentType]


def test_open_variadic_parameter_is_given_to_the_nested_generic() -> None:
    class Outer[*Ts](State):
        inner: Row[*Ts]  # pyright: ignore[reportInvalidTypeArguments]

    value = Outer[int, str](inner=Row[int, str](cells=(1, "a")))  # pyright: ignore[reportArgumentType]

    assert value.inner.cells == (1, "a")

    with pytest.raises(ValidationError):
        Outer[int, str](inner=Row[str, str](cells=("a", "b")))  # pyright: ignore[reportArgumentType]


def test_open_parameter_specification_is_given_to_the_nested_generic() -> None:
    class Outer[**P](State):
        handler: Handler[P, int]  # pyright: ignore[reportInvalidTypeArguments]

    accepted = Handler[[int], int](call=lambda value: value)
    refused = Handler[[str], int](call=lambda _: 1)

    assert Outer[[int]](handler=accepted).handler is accepted

    with pytest.raises(ValidationError):
        Outer[[int]](handler=refused)


def test_lone_parameter_specification_may_be_written_without_a_list() -> None:
    class Only[**P](State):
        call: Callable[P, None]

    assert Only[int, str] is Only[[int, str]]
    assert Only[...] is Only[...]


def test_variance_is_taken_through_a_nested_generic_state() -> None:
    class Wrapper[T](State):
        sink: Sink[T]  # pyright: ignore[reportInvalidTypeArguments]

    assert issubclass(Wrapper[Animal], Wrapper[Dog])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Wrapper[Dog], Wrapper[Animal])  # pyright: ignore[reportArgumentType]


# an unspecialized generic stands for the defaults of its parameters (PEP 696)


def test_unspecialized_generic_validates_against_the_defaults() -> None:
    class Box[T = int](State):
        value: T

    assert Box(value=1).value == 1

    with pytest.raises(ValidationError):
        Box(value="x")  # pyright: ignore[reportArgumentType]

    assert Box[str](value="x").value == "x"


def test_unspecialized_generic_without_a_default_takes_anything() -> None:
    class Open[T](State):
        value: T

    assert Open(value="x").value == "x"
    assert Open(value=1).value == 1


def test_unspecialized_generic_mixes_defaulted_and_open_parameters() -> None:
    class Mixed[A, B = str](State):
        first: A
        second: B

    assert Mixed(first=object(), second="x").second == "x"

    with pytest.raises(ValidationError):
        Mixed(first=1, second=2)  # pyright: ignore[reportArgumentType]


def test_unspecialized_default_refers_to_an_earlier_parameter() -> None:
    class Chain[A = int, B = A](State):
        first: A
        second: B

    assert Chain(first=1, second=2).second == 2

    with pytest.raises(ValidationError):
        Chain(first=1, second="x")  # pyright: ignore[reportArgumentType]


def test_unspecialized_default_applies_to_variadic_and_signature_parameters() -> None:
    class Tail[*Ts = *tuple[int, str]](State):
        cells: tuple[*Ts]

    assert Tail(cells=(1, "a")).cells == (1, "a")

    with pytest.raises(ValidationError):
        Tail(cells=("a", 1))  # pyright: ignore[reportArgumentType]


def test_unspecialized_defaulted_class_is_not_its_default_variant() -> None:
    class Box[T = int](State):
        value: T

    assert Box is not Box[int]
    assert isinstance(Box(value=1), Box)


def test_unspecialized_variadic_parameter_keeps_the_elements_around_it() -> None:
    class Framed[*Ts](State):
        cells: tuple[int, *Ts, str]

    assert Framed(cells=(1, "z")).cells == (1, "z")
    assert Framed(cells=(1, None, 2.5, "z")).cells == (1, None, 2.5, "z")

    with pytest.raises(ValidationError):
        Framed(cells=("s", "z"))  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError):
        Framed(cells=(1, 2))  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError):
        Framed(cells=(1,))  # pyright: ignore[reportArgumentType]

    assert Framed[bytes](cells=(1, b"x", "z")).cells == (1, b"x", "z")


class Leaf(State):
    value: int


class Leading[*Ts](State):
    cells: tuple[Leaf, *Ts]


class Trailing[*Ts](State):
    cells: tuple[*Ts, Leaf]


def test_unspecialized_variadic_parameter_keeps_a_state_element_around_it() -> None:
    leading: Any = Leading
    trailing: Any = Trailing
    assert leading.from_mapping({"cells": [{"value": 1}, "a", None]}).cells == (
        Leaf(value=1),
        "a",
        None,
    )
    assert leading.from_mapping({"cells": [{"value": 1}]}).cells == (Leaf(value=1),)
    assert trailing.from_mapping({"cells": [1, "a", {"value": 1}]}).cells == (
        1,
        "a",
        Leaf(value=1),
    )

    with pytest.raises(ValidationError) as exc:
        leading.from_mapping({"cells": []})
    assert exc.value.path == (".cells",)

    with pytest.raises(ValidationError) as exc:
        trailing.from_mapping({"cells": [1, "a", 2]})
    assert exc.value.path == (".cells", "[2]")


def test_variadic_parameter_specialized_with_an_unbounded_tuple() -> None:
    open_leading: Any = Leading[*tuple[int, ...]]
    assert open_leading.from_mapping({"cells": [{"value": 1}]}).cells == (Leaf(value=1),)
    assert open_leading.from_mapping({"cells": [{"value": 1}, 2, 3]}).cells == (
        Leaf(value=1),
        2,
        3,
    )

    with pytest.raises(ValidationError) as exc:
        open_leading.from_mapping({"cells": [{"value": 1}, 2, "x"]})
    assert exc.value.path == (".cells", "[2]")

    framed: Any = Leading[str, *tuple[int, ...]]
    assert framed.from_mapping({"cells": [{"value": 1}, "a", 2]}).cells == (Leaf(value=1), "a", 2)

    with pytest.raises(ValidationError) as exc:
        framed.from_mapping({"cells": [{"value": 1}, 1, 2]})
    assert exc.value.path == (".cells", "[1]")

    trailed: Any = Trailing[*tuple[int, ...]]
    assert trailed.from_mapping({"cells": [1, 2, {"value": 1}]}).cells == (1, 2, Leaf(value=1))

    both: Any = Trailing[str, *tuple[int, ...]]
    assert both.from_mapping({"cells": ["a", 1, {"value": 1}]}).cells == ("a", 1, Leaf(value=1))


def test_variadic_parameter_specialized_with_a_fixed_tuple_is_spliced() -> None:
    fixed: Any = Leading[int, str]
    assert fixed.from_mapping({"cells": [{"value": 1}, 1, "a"]}).cells == (Leaf(value=1), 1, "a")

    with pytest.raises(ValidationError):
        fixed.from_mapping({"cells": [{"value": 1}, 1]})

    spliced: Any = Leading[*tuple[int, str]]
    assert spliced.from_mapping({"cells": [{"value": 1}, 1, "a"]}).cells == (Leaf(value=1), 1, "a")


def test_open_tuple_of_variadic_parameter_round_trips_and_describes_itself() -> None:
    leading: Any = Leading
    value: Any = leading.from_mapping({"cells": [{"value": 1}, 2]})
    assert leading.from_json(value.to_json()) == value

    schema: Any = json.loads(leading.json_schema())["properties"]["cells"]
    assert len(schema["prefixItems"]) == 1
    assert "items" in schema


@pytest.mark.parametrize("arguments", [(int, ...), (...,), (..., int)])
def test_variadic_parameter_refuses_an_ellipsis(arguments: tuple[Any, ...]) -> None:
    leading: Any = Leading
    with pytest.raises(TypeError, match=r"Ellipsis|\.\.\."):
        leading[arguments]


class Defaulted[*Ts = *tuple[int, ...]](State):
    cells: tuple[str, *Ts]


class DefaultedPair[*Ts = *tuple[int, str]](State):
    cells: tuple[*Ts]


def test_variadic_parameter_default_of_an_unbounded_tuple_is_bound() -> None:
    defaulted: Any = Defaulted
    assert defaulted(cells=("a",)).cells == ("a",)
    assert defaulted(cells=("a", 1, 2)).cells == ("a", 1, 2)

    with pytest.raises(ValidationError) as exc:
        defaulted(cells=("a", 1, "x"))
    assert exc.value.path == (".cells", "[2]")

    # as it is when it is given
    with pytest.raises(ValidationError):
        cells: dict[str, Any] = {"cells": ("a", 1, "x")}
        Defaulted[*tuple[int, ...]](**cells)

    assert DefaultedPair(cells=(1, "a")).cells == (1, "a")


def test_unpack_and_star_spell_the_same_variant() -> None:
    leading: Any = Leading
    starred: Any = leading[*tuple[int, ...]]
    unpacked: Any = leading[Unpack[tuple[int, ...]]]  # noqa: UP044 - the spelling under test

    assert starred is unpacked
    assert starred.__name__ == unpacked.__name__
    cells: dict[str, Any] = {"cells": [{"value": 1}, 2]}
    assert starred.from_mapping(cells) == unpacked.from_mapping(cells)

    mixed: Any = leading[str, Unpack[tuple[int, ...]]]  # noqa: UP044 - the spelling under test
    assert mixed is leading[str, *tuple[int, ...]]


class SequenceForm(State):
    cells: tuple[int, ...]


class UnpackedForm(State):
    cells: tuple[*tuple[int, ...]]


class Unbound[*Ts](State):
    cells: tuple[*Ts]


def test_unbounded_tuple_has_one_representation() -> None:
    unbound: Any = Unbound
    schemas: list[Any] = [
        json.loads(cls.json_schema())["properties"]["cells"] for cls in (SequenceForm, UnpackedForm)
    ]
    assert schemas[0] == schemas[1] == {"type": "array", "items": {"type": "integer"}}
    assert json.loads(unbound.json_schema())["properties"]["cells"]["type"] == "array"

    forms: list[Any] = [
        annotations.resolve_attribute(
            annotation,
            localns=None,
            module=__name__,
            resolved_parameters={},
            recursion_guard={},
        )
        for annotation in (tuple[int, ...], tuple[*tuple[int, ...]], tuple[*tuple[Any, ...]])
    ]
    assert all(isinstance(form, annotations.SequenceAttribute) for form in forms)

    for cls in (SequenceForm, UnpackedForm):
        assert cls.from_mapping({"cells": [1, 2]}).cells == (1, 2)
        assert cls.from_json('{"cells": [1, 2]}').cells == (1, 2)
        with pytest.raises(ValidationError) as exc:
            cls.from_mapping({"cells": [1, "x"]})
        assert exc.value.path == (".cells", "[1]")

    assert unbound.from_mapping({"cells": [1, "a"]}).cells == (1, "a")
    assert Unbound[*tuple[int, ...]].from_mapping({"cells": [1, 2]}).cells == (1, 2)


def test_signature_parameter_of_a_callable_is_contravariant() -> None:
    class Receiver[**P](State):
        call: Callable[P, None]

    # a receiver of any animal is a receiver of a dog
    assert issubclass(Receiver[[Animal]], Receiver[[Dog]])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Receiver[[Dog]], Receiver[[Animal]])  # pyright: ignore[reportArgumentType]


def test_specialized_instance_check_trusts_the_construction() -> None:
    checks: list[Any] = []

    def verify(value: Any) -> Any:
        checks.append(value)
        return value

    class Box[T](State):
        value: Annotated[T, Verifier(verify)]

    box = Box[int](value=1)
    checks.clear()

    assert isinstance(box, Box[int])  # pyright: ignore[reportArgumentType]
    assert checks == []  # nothing is verified again - the instance can't have changed
    assert not isinstance(Box[str](value="x"), Box[int])  # pyright: ignore[reportArgumentType]


# what a type alias and a Concatenate say about a parameter

type Callback[T] = Callable[[T], None]


def test_variance_is_read_through_a_type_alias() -> None:
    class Wrapped[T](State):
        call: Callback[T]

    assert issubclass(Wrapped[Animal], Wrapped[Dog])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Wrapped[Dog], Wrapped[Animal])  # pyright: ignore[reportArgumentType]


def test_variance_is_read_through_a_concatenate() -> None:
    class Prefixed[**P](State):
        call: Callable[Concatenate[int, P], None]

    assert issubclass(Prefixed[[Animal]], Prefixed[[Dog]])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Prefixed[[Dog]], Prefixed[[Animal]])  # pyright: ignore[reportArgumentType]


def test_variance_is_taken_through_a_nested_generic_with_a_variadic_parameter() -> None:
    class Consuming[*Ts, U](State):
        call: Callable[[U], None]

    class Wrapper[T](State):
        inner: Consuming[int, str, T]

    assert parameter_variances(Wrapper) == {"T": "contra"}
    assert issubclass(Wrapper[Animal], Wrapper[Dog])  # pyright: ignore[reportArgumentType]
    assert not issubclass(Wrapper[Dog], Wrapper[Animal])  # pyright: ignore[reportArgumentType]


def test_argument_variances_follow_the_arguments_around_a_variadic_parameter() -> None:
    class Mixed[T, *Ts, U](State):
        call: Callable[[U], T]

    assert argument_variances(Mixed, 4) == ["co", "co", "co", "contra"]
    assert argument_variances(Mixed, 2) == ["co", "contra"]


def test_bound_arguments_are_split_around_a_variadic_parameter() -> None:
    class Mixed[T, *Ts, U](State):
        value: T

    bindings, flat = bind_type_arguments(Mixed, (int, str, bytes, float))

    assert [argument for _, argument in bindings] == [int, (str, bytes), float]
    assert flat == (int, str, bytes, float)

    with pytest.raises(TypeError):
        bind_type_arguments(Mixed, (int,))


def test_recursion_keys_of_specializations_are_stable() -> None:
    type_key: Any = vars(annotations)["_TypeKey"]

    class Node[T](State):
        value: T

    def key() -> Any:
        return type_key(
            Node,
            (
                annotations.resolve_attribute(
                    Sequence[int],
                    module=__name__,
                    resolved_parameters={},
                    recursion_guard={},
                ),
            ),
        )

    # equal records have to give equal keys - an address would differ between them
    assert key() == key()
    assert hash(key()) == hash(key())
    assert "SequenceAttribute(" in key().arguments
    assert "object at 0x" not in key().arguments


# metadata of an annotated type parameter


def _positive(value: int) -> int:
    if value <= 0:
        raise ValueError("not positive")

    return value


class _Validated[T](State):
    value: Annotated[T, Validator(_positive)]


class _Secret[T](State):
    secret: Annotated[T, Sensitive()]


class _Aliased[T](State):
    value: Annotated[T, Alias("v")]


class _Described[T](State):
    value: Annotated[T, Description("the value")]


class _OptionalSecret[T](State):
    secret: Annotated[T | None, Sensitive()] = None


class _SecretItems[T](State):
    secrets: Annotated[Sequence[T], Sensitive()]


@pytest.mark.parametrize("validated", [_Validated[int], _Validated])
def test_annotated_parameter_keeps_its_validator(validated: type[_Validated[int]]) -> None:
    assert validated(value=1).value == 1
    with pytest.raises(ValidationError):
        validated(value=-1)


@pytest.mark.parametrize(
    "secret",
    [
        _Secret[str](secret="hunter2"),
        _Secret(secret="hunter2"),
        _OptionalSecret[str](secret="hunter2"),
        _SecretItems[str](secrets=("hunter2",)),
    ],
)
def test_annotated_parameter_stays_sensitive(secret: State) -> None:
    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)


@pytest.mark.parametrize("aliased", [_Aliased[int], _Aliased])
def test_annotated_parameter_keeps_its_alias(aliased: type[_Aliased[int]]) -> None:
    assert aliased.from_mapping({"v": 3}).value == 3
    assert aliased(value=3).to_mapping() == {"v": 3}


def test_annotated_parameter_keeps_its_description() -> None:
    assert _Described[int].__SPECIFICATION__["properties"]["value"] == {
        "type": "integer",
        "description": "the value",
    }


class _Payload(TypedDict):
    name: str


def test_typed_dict_resolution_leaves_no_self_behind() -> None:
    guard: dict[Any, Any] = {}
    annotations.resolve_attribute(
        _Payload,
        module=__name__,
        resolved_parameters={},
        recursion_guard=guard,
    )
    assert "Self" not in guard


class _Partial[T](TypedDict):
    required: Required[T]
    optional: NotRequired[T]


class _HoldsPartial[T](State):
    payload: _Partial[T]


def test_special_forms_wrapping_a_parameter_resolve_it() -> None:
    held = _HoldsPartial[int](payload={"required": 1})
    assert held.payload == {"required": 1}
    with pytest.raises(ValidationError):
        _HoldsPartial[int](payload={"required": "one"})  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError):
        _HoldsPartial[int](payload={"required": 1, "optional": "one"})  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError):
        _HoldsPartial[int](payload={"optional": 1})  # pyright: ignore[reportArgumentType]


class _Collections[T](State):
    sequence: Sequence[T] = ()
    mapping: Mapping[str, T] | None = None
    unique: Set[T] | None = None
    listed: list[T] | None = None


class _ItemsOf[T](TypedDict):
    items: Sequence[T]


class _HoldsItems(State):
    payload: _ItemsOf[int]


@pytest.mark.parametrize(
    "values",
    (
        {"sequence": ["one"]},
        {"mapping": {"key": "one"}},
        {"unique": {"one"}},
        {"listed": ["one"]},
    ),
)
def test_collections_of_a_parameter_validate_their_elements(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _Collections[int](**values)


def test_collections_of_a_parameter_accept_matching_elements() -> None:
    held = _Collections[int](sequence=[1], mapping={"key": 2}, unique={3}, listed=[4])
    assert held.sequence == (1,)
    assert held.mapping == {"key": 2}
    assert held.unique == {3}
    assert held.listed == (4,)


def test_typed_dict_collection_of_a_parameter_validates_its_elements() -> None:
    assert _HoldsItems(payload={"items": [1]}).payload == {"items": (1,)}
    with pytest.raises(ValidationError):
        _HoldsItems(payload={"items": ["one"]})  # pyright: ignore[reportArgumentType]


# the variances of a generic are kept as a whole, never filled in a part at a time


def test_variances_cell_holds_the_first_complete_mapping_published() -> None:
    cell: VariancesCell = VariancesCell()
    assert cell.variances is None

    first: Any = {"T": "co", "U": "inv"}
    cell.publish(first)
    cell.publish({"T": "inv"})
    assert cell.variances is first


def test_generic_state_keeps_the_variances_worked_out_in_its_cell() -> None:
    class Box[T](State):
        value: T

    cell: VariancesCell = Box.__VARIANCES__
    assert cell.variances is None  # not asked for yet
    worked_out = parameter_variances(Box)
    assert cell.variances is worked_out
    assert parameter_variances(Box) is worked_out
