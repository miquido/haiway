import collections.abc
import gc
import typing
import weakref
from collections.abc import Callable, Sequence
from datetime import date, datetime
from types import GenericAlias
from typing import Any, Literal, Protocol, TypeVar

import pytest
from pytest import mark, raises

from haiway import Default, Missing, State, ValidationError
from haiway.attributes.state import StateMeta


class Animal:
    pass


class Dog(Animal):
    pass


class Cat(Animal):
    pass


class Puppy(Dog):
    pass


class Box[T](State):
    value: T


class Pair[A, B](State):
    first: A
    second: B


class Holder(State):
    box: Box[Animal]


# --- identity of variants ---------------------------------------------------


def test_specialization_is_cached_per_arguments() -> None:
    assert Box[int] is Box[int]
    assert Pair[int, str] is Pair[int, str]


def test_variants_with_different_arguments_are_different_classes() -> None:
    assert Box[int] is not Box[str]
    assert Pair[int, str] is not Pair[str, int]
    assert Box[int] is not Box


def test_variant_has_descriptive_name_and_keeps_origin_details() -> None:
    assert Box[int].__name__ == "Box[int]"
    assert Pair[int, str].__name__ == "Pair[int,str]"
    assert Box[int].__origin__ is Box
    assert Box[int].__args__ == (int,)
    assert Box[int].__TYPE_PARAMETERS__ == {"T": int}
    assert Pair[int, str].__TYPE_PARAMETERS__ == {"A": int, "B": str}
    assert Box[int].__module__ == Box.__module__


def test_instances_are_of_their_exact_variant() -> None:
    assert type(Box[int](value=1)) is Box[int]
    assert type(Box(value=1)) is Box


def test_variants_share_the_attribute_names_of_their_origin() -> None:
    assert [field.name for field in Box[int].__FIELDS__] == ["value"]
    assert Box[int].__match_args__ == ("value",)


def test_specializing_with_type_variable_returns_alias() -> None:
    parameter = TypeVar("parameter")
    alias = Box[parameter]

    assert isinstance(alias, GenericAlias)
    assert alias.__origin__ is Box


@mark.parametrize(
    "specialize",
    [
        lambda: Pair[int],  # ty: ignore[invalid-type-arguments]
        lambda: Box[int][str],  # ty: ignore[not-subscriptable]
        lambda: State[int],
    ],
    ids=["wrong-arity", "re-specialization", "non-generic"],
)
def test_invalid_specialization_is_rejected(specialize: Callable[[], object]) -> None:
    with raises(TypeError, match=r"specialize|type arguments"):
        specialize()


def test_specialization_cache_does_not_keep_dynamic_classes_alive() -> None:
    def create() -> weakref.ReferenceType[type[Any]]:
        class Dynamic[T](State):
            value: T

        assert Dynamic[int] is Dynamic[int]
        return weakref.ref(Dynamic)

    reference = create()
    gc.collect()

    assert reference() is None


def test_specialization_with_unhashable_argument_is_not_cached() -> None:
    first = Box[Literal[[1]]]  # ty: ignore[invalid-type-form]
    second = Box[Literal[[1]]]  # ty: ignore[invalid-type-form]

    assert first(value=[1]).value == [1]
    assert first is not second
    assert Box[int] is Box[int]


def test_metaclass_finality_is_not_skipped_by_empty_type_parameters() -> None:
    with raises(TypeError, match="final"):
        StateMeta(
            "Derived",
            (Pair,),
            {"__module__": __name__},
            type_parameters={},
        )


# --- equality and hashing ---------------------------------------------------


def test_instances_of_different_variants_are_not_equal() -> None:
    assert Box[int](value=1) == Box[int](value=1)
    assert Box[int](value=1) != Box[float](value=1.0)
    assert Box[int](value=1) != Box(value=1)
    assert hash(Box[int](value=1)) != hash(Box[str](value="1"))
    assert hash(Box[int](value=1)) == hash(Box[int](value=1))


# --- validation against parameters ------------------------------------------


def test_variant_validates_values_against_its_arguments() -> None:
    assert Box[int](value=5.0).value == 5  # ty: ignore[invalid-argument-type]

    with raises(ValidationError):
        Box[int](value="x")  # ty: ignore[invalid-argument-type]

    with raises(ValidationError):
        Box[Dog](value=Animal())  # ty: ignore[invalid-argument-type]

    assert isinstance(Box[Dog](value=Puppy()).value, Puppy)


def test_unspecialized_generic_accepts_any_value() -> None:
    assert Box(value="text").value == "text"
    assert Box(value=3).value == 3


def test_updating_validates_against_arguments() -> None:
    box = Box[int](value=1)

    assert box.updating(value=3.0).value == 3

    with raises(ValidationError):
        box.updating(value="x")


def test_validate_converts_mapping_into_exact_variant() -> None:
    box = Box[int].validate({"value": 7.0})

    assert type(box) is Box[int]
    assert box.value == 7


def test_validate_accepts_instance_of_same_or_narrower_variant() -> None:
    dog_box = Box[Dog](value=Dog())

    assert Box[Dog].validate(dog_box) is dog_box
    assert Box[Animal].validate(dog_box) is dog_box


def test_validate_rejects_instance_of_wider_or_unrelated_variant() -> None:
    with raises(TypeError):
        Box[Dog].validate(Box[Animal](value=Dog()))

    with raises(TypeError):
        Box[int].validate(Box[str](value="a"))


def test_nested_variant_attribute_keeps_the_provided_narrower_variant() -> None:
    dog_box = Box[Dog](value=Dog())

    assert Holder(box=dog_box).box is dog_box  # ty: ignore[invalid-argument-type]


def test_nested_variant_attribute_builds_declared_variant_from_mapping() -> None:
    holder = Holder(box={"value": Dog()})  # ty: ignore[invalid-argument-type]

    assert type(holder.box) is Box[Animal]


def test_nested_variant_attribute_rejects_unrelated_variant() -> None:
    with raises(ValidationError):
        Holder(box=Box[int](value=1))  # ty: ignore[invalid-argument-type]


# --- relation of parameters is preserved ------------------------------------


@mark.parametrize(
    ("variant", "other", "expected"),
    [
        (Box[int], Box[int], True),
        (Box[int], Box[str], False),
        (Box[Dog], Box[Animal], True),  # covariant
        (Box[Animal], Box[Dog], False),
        (Box[Puppy], Box[Animal], True),  # transitively
        (Box[Dog], Box[Cat], False),  # siblings
        (Box[int], Box[Any], True),
        (Box[Any], Box[int], True),
        (Box[int], Box, True),  # a variant is a kind of its origin
        (Box, Box[int], True),  # an origin matches whatever its variants match
        (Box[int], State, True),
        (Pair[Dog, int], Pair[Animal, int], True),
        (Pair[Dog, int], Pair[Animal, str], False),
        (Pair[Animal, int], Pair[Dog, int], False),
        (Pair[Dog, Puppy], Pair[Animal, Dog], True),
        (Box[int], Pair[int, int], False),  # different generics
        (Box[Sequence[int]], Box[Sequence[int]], True),
        (Box[tuple[int]], Box[Sequence[int]], False),  # non class arguments match only when equal
        (Box[int | str], Box[int | str], True),
        (Box[int], Box[int | str], True),  # a member of the union
        (Box[int | str], Box[int], False),
    ],
)
def test_subclass_relation_follows_parameters(
    variant: type[State],
    other: type[State],
    expected: bool,
) -> None:
    assert issubclass(variant, other) is expected


def test_relation_is_preserved_through_nested_parameters() -> None:
    assert issubclass(Box[Box[Dog]], Box[Box[Animal]])
    assert not issubclass(Box[Box[Animal]], Box[Box[Dog]])
    assert not issubclass(Box[Box[Dog]], Box[Box[Cat]])
    assert issubclass(Box[Pair[Dog, int]], Box[Pair[Animal, int]])
    assert not issubclass(Box[Pair[Dog, int]], Box[Pair[Animal, str]])
    assert Box[Box[Dog]] is not Box[Box[Animal]]

    inner = Box[Dog](value=Dog())
    nested = Box[Box[Dog]](value=inner)

    assert isinstance(nested, Box[Box[Animal]])
    assert not isinstance(nested, Box[Box[Cat]])


def test_collections_of_variants_accept_narrower_variants() -> None:
    class Shelf(State):
        boxes: Sequence[Box[Animal]]

    shelf = Shelf(boxes=[Box[Dog](value=Dog()), Box[Cat](value=Cat())])  # ty: ignore[invalid-argument-type]

    assert [type(box) for box in shelf.boxes] == [Box[Dog], Box[Cat]]

    with raises(ValidationError, match=r"\.boxes"):
        Shelf(boxes=[Box[int](value=1)])  # ty: ignore[invalid-argument-type]


def test_instance_relation_follows_parameters() -> None:
    dog_box = Box[Dog](value=Dog())

    assert isinstance(dog_box, Box[Dog])
    assert isinstance(dog_box, Box[Animal])
    assert isinstance(dog_box, Box)
    assert not isinstance(dog_box, Box[Cat])
    assert not isinstance(Box[Animal](value=Animal()), Box[Dog])


def test_instance_check_inspects_values_of_unspecialized_instances() -> None:
    assert isinstance(Box(value=1), Box[int])
    assert isinstance(Box(value=Dog()), Box[Animal])
    assert not isinstance(Box(value="s"), Box[int])
    assert not isinstance(Box(value=Animal()), Box[Dog])


def test_instance_check_of_non_specialized_state_is_nominal() -> None:
    assert isinstance(Box[int](value=1), State)
    assert not isinstance(object(), Box[int])
    assert not isinstance(Holder(box=Box[Animal](value=Animal())), Box[int])


@mark.parametrize(
    ("argument", "good", "bad"),
    [
        (int, 1, "1"),
        (float, 1.5, 1),
        (bool, True, 1),
        (str, "a", 1),
        (bytes, b"a", "a"),
        (list[int], [1], 5),
        (Sequence[int], (1,), "text"),
        (dict[str, int], {"a": 1}, [("a", 1)]),
        (Any, object(), None),
    ],
    ids=lambda value: getattr(value, "__name__", None) or repr(value)[:12],
)
def test_instance_check_of_unspecialized_instance_by_argument(
    argument: object,
    good: object,
    bad: object,
) -> None:
    variant: type[Any] = Box[argument]  # ty: ignore[invalid-type-form]

    assert isinstance(Box(value=good), variant)
    if argument is not Any:
        assert not isinstance(Box(value=bad), variant)


def test_variant_inheriting_class_relation_is_rejected() -> None:
    with raises(TypeError, match="final"):

        class Narrowed(Box[int]):
            pass


# --- schema of variants -----------------------------------------------------


def test_json_schema_is_resolved_per_variant() -> None:
    assert Box[int].json_schema() != Box[str].json_schema()
    assert '"value": {"type": "integer"}' in Box[int].json_schema()
    assert '"value": {"type": "string"}' in Box[str].json_schema()


def test_variant_of_unserializable_argument_has_no_schema() -> None:
    class Opaque:
        pass

    assert Box[Opaque].json_schema(required=False) is None
    with raises(TypeError):
        Box[Opaque].json_schema()


def test_nested_variant_schema_embeds_the_declared_arguments() -> None:
    class IntHolder(State):
        box: Box[int]

    schema = IntHolder.json_schema()

    assert '"box": {"type": "object", "properties": {"value": {"type": "integer"}}' in schema


# --- bounds and defaults ----------------------------------------------------


def test_bounded_parameter_validates_values_against_the_argument() -> None:
    class Bounded[T: Animal](State):
        value: T

    assert isinstance(Bounded[Dog](value=Puppy()).value, Puppy)

    with raises(ValidationError):
        Bounded[Dog](value=Animal())  # ty: ignore[invalid-argument-type]


class Bounded[T: Animal](State):
    value: T


class Constrained[T: (int, str)](State):
    value: T


class UnionBounded[T: int | str](State):
    value: T


type DogAlias = Dog
type IntAlias = int


@mark.parametrize(
    "argument",
    [Animal, Dog, Puppy, Any, Dog | Cat, Dog | Puppy, "Animal", DogAlias],
    ids=repr,
)
def test_bound_admits_matching_arguments(argument: object) -> None:
    assert Bounded[argument].__args__ == (argument,)  # ty: ignore[invalid-type-form]


@mark.parametrize(
    "argument",
    [int, object, Animal | int, None, Literal["a"], IntAlias],
    ids=repr,
)
def test_bound_refuses_arguments_outside_of_it(argument: object) -> None:
    with raises(TypeError, match="is bound to 'Animal'"):
        Bounded[argument]  # ty: ignore[invalid-type-form]


@mark.parametrize("argument", [int, str, Any, Literal["a"], Literal[1]])
def test_constraints_admit_matching_arguments(argument: object) -> None:
    assert Constrained[argument].__args__ == (argument,)  # ty: ignore[invalid-type-form]


@mark.parametrize(
    "argument",
    [float, bytes, bool, int | str, int | float, None, Literal[1.5], Literal[True]],  # ty: ignore[invalid-type-form]
)
def test_constraints_refuse_other_arguments(argument: object) -> None:
    with raises(TypeError, match="is constrained to 'int', 'str'"):
        Constrained[argument]  # ty: ignore[invalid-type-form]


def test_union_bound_admits_members_and_refuses_others() -> None:
    assert UnionBounded[int].__args__ == (int,)
    assert UnionBounded[int | str].__args__ == (int | str,)

    with raises(TypeError, match="is bound to"):
        UnionBounded[float]  # ty: ignore[invalid-type-arguments]


def test_bound_violation_names_unions_as_written() -> None:
    with raises(TypeError, match=r"with 'float \| None' - 'T' is bound to 'int \| str'"):
        UnionBounded[float | None]  # ty: ignore[invalid-type-arguments]

    with raises(TypeError, match=r"with 'collections.abc.Sequence\[int\] \| None'"):
        UnionBounded[Sequence[int] | None]  # ty: ignore[invalid-type-arguments]


def test_bound_of_generic_alias_argument_follows_its_origin() -> None:
    class SequenceBounded[T: Sequence[Any]](State):
        value: T

    assert SequenceBounded[tuple[int, ...]].__args__ == (tuple[int, ...],)
    assert SequenceBounded[list[int]].__args__ == (list[int],)

    with raises(TypeError, match="is bound to"):
        SequenceBounded[dict[str, int]]  # ty: ignore[invalid-type-arguments]


def test_bound_which_can_not_be_decided_on_classes_admits_the_argument() -> None:
    class Shape(Protocol):  # not runtime checkable - no class relation to check
        def area(self) -> int: ...

    class Shaped[T: Shape](State):
        value: T

    assert Shaped[Dog].__args__ == (Dog,)  # ty: ignore[invalid-type-arguments]


def test_refused_specialization_is_not_cached() -> None:
    with raises(TypeError):
        Bounded[int]  # ty: ignore[invalid-type-arguments]

    with raises(TypeError):
        Bounded[int]  # ty: ignore[invalid-type-arguments]


def test_multiple_parameters_are_each_checked() -> None:
    class Mixed[A: Animal, B: (int, str)](State):
        first: A
        second: B

    assert Mixed[Dog, int].__args__ == (Dog, int)

    with raises(TypeError, match="'A' is bound"):
        Mixed[int, int]  # ty: ignore[invalid-type-arguments]

    with raises(TypeError, match="'B' is constrained"):
        Mixed[Dog, float]  # ty: ignore[invalid-type-arguments]


def test_unbounded_parameters_accept_anything() -> None:
    assert Box[object].__args__ == (object,)
    assert Box[None].__args__ == (None,)
    assert Box[int | None].__args__ == (int | None,)


def test_defaults_are_carried_over_to_variants() -> None:
    class Defaulted[T](State):
        value: T
        label: str = "default"

    assert Defaulted[int](value=1).label == "default"
    assert Defaulted[int](value=1, label="x").label == "x"


def test_variant_refuses_missing_default_its_annotation_does_not_accept() -> None:
    class MissingDefault[T](State):
        value: T = Missing  # ty: ignore[invalid-assignment]

    assert MissingDefault().value is Missing
    with raises(TypeError, match="defaults to Missing"):
        MissingDefault[int]


def test_variant_keeps_declared_default_of_its_origin() -> None:
    class Defaulted[T](State):
        value: T = Default(3)  # ty: ignore[invalid-assignment]

    assert Defaulted[int]().value == 3


def test_variant_calls_factory_default_for_each_instance() -> None:
    calls: list[int] = []

    def make() -> list[int]:
        calls.append(len(calls))
        return list(calls)

    class Produced[T](State):
        value: T = Default(factory=make)  # ty: ignore[invalid-assignment]

    assert Produced[Sequence[int]]().value == (0,)
    assert Produced[Sequence[int]]().value == (0, 1)
    assert calls == [0, 1]


def test_specialization_serializes_and_round_trips() -> None:
    box = Box[int](value=3)

    assert Box[int].from_json(box.to_json()) == box
    assert Box[int].from_mapping(box.to_mapping()) == box
    assert Box[int].from_mapping(box.to_basic_object()) == box


class Forward:
    pass


class Named[Value](State):
    value: Value


class Signature[**P](State):
    value: int


class Variadic[*Values](State):
    values: tuple[int, *Values]


def _local_state() -> type[Any]:
    class Item(State):
        number: int

    return Item


Local: Any = _local_state()


@mark.parametrize(
    ("argument", "name"),
    [
        (int, "Named[int]"),
        (None, "Named[None]"),
        (type(None), "Named[None]"),
        (Any, "Named[Any]"),
        (list[int], "Named[list[int]]"),
        (typing.List[int], "Named[list[int]]"),  # noqa: UP006
        (collections.abc.Sequence[int], "Named[Sequence[int]]"),
        (tuple[int, ...], "Named[tuple[int, ...]]"),
        (tuple[()], "Named[tuple[()]]"),
        (tuple[int, str], "Named[tuple[int, str]]"),
        (int | None, "Named[int | None]"),
        (typing.Optional[int], "Named[int | None]"),  # noqa: UP045
        (typing.Union[int, str], "Named[int | str]"),  # noqa: UP007
        (list[int | None], "Named[list[int | None]]"),
        (Literal["a"], "Named[Literal['a']]"),
        (Literal["typing.x"], "Named[Literal['typing.x']]"),
        (Literal["a", 1], "Named[Literal['a', 1]]"),
        (dict[str, list[int]], "Named[dict[str, list[int]]]"),
        (collections.abc.Callable[[int], str], "Named[Callable[[int], str]]"),
        (Box[int], "Named[Box[int]]"),
        (Box[list[int]], "Named[Box[list[int]]]"),
        (dict[str, Box[list[int]]], "Named[dict[str, Box[list[int]]]]"),
        (list[Local], "Named[list[Item]]"),
        (list["Forward"], "Named[list[Forward]]"),
        (typing.ForwardRef("Forward"), "Named[Forward]"),
    ],
)
def test_specialization_name_spells_its_arguments(argument: object, name: str) -> None:
    assert Named[argument].__name__ == name  # ty: ignore[invalid-type-form]


@mark.parametrize(
    ("arguments", "name"),
    [
        ([int, str], "Signature[[int, str]]"),
        ((int,), "Signature[[int]]"),
        ([], "Signature[()]"),
        (..., "Signature[...]"),
        (list[int], "Signature[[list[int]]]"),
        ([list[int], Literal["a"]], "Signature[[list[int], Literal['a']]]"),
    ],
)
def test_specialization_name_spells_the_signature_of_a_parameter_specification(
    arguments: object,
    name: str,
) -> None:
    assert Signature[arguments].__name__ == name  # ty: ignore[invalid-type-form]


_UNBOUNDED: Any = tuple[str, ...]


@mark.parametrize(
    ("arguments", "name"),
    [
        ((), "Variadic[]"),
        ((str,), "Variadic[str]"),
        ((int, str), "Variadic[int,str]"),
        ((list[int], str | None), "Variadic[list[int],str | None]"),
        ((typing.Unpack[tuple[str, ...]],), "Variadic[*tuple[str, ...]]"),
        ((*_UNBOUNDED,), "Variadic[*tuple[str, ...]]"),
        ((int, *_UNBOUNDED), "Variadic[int,*tuple[str, ...]]"),
        ((Literal["a,b"],), "Variadic[Literal['a,b']]"),
    ],
)
def test_specialization_name_spells_the_arguments_of_a_variadic_parameter(
    arguments: object,
    name: str,
) -> None:
    assert Variadic[arguments].__name__ == name  # ty: ignore[invalid-type-form]


class _Held[T](State):
    value: T


class _HoldingInt(State):
    held: _Held[int]


def test_a_bool_variant_is_no_int_variant() -> None:
    # a bool is an int to the language, not to an annotation - validation refuses it
    assert not issubclass(_Held[bool], _Held[int])
    assert not isinstance(_Held[bool](value=True), _Held[int])
    assert not isinstance(_Held(value=True), _Held[int])
    assert not issubclass(_Held[datetime], _Held[date])
    assert not issubclass(_Held[_Held[bool]], _Held[_Held[int]])
    assert not issubclass(_Held[bool], _Held[int | None])
    assert not issubclass(_Held[datetime | None], _Held[date | None])
    assert issubclass(_Held[int], _Held[int | None])
    assert issubclass(_Held[int | None], _Held[int | str | None])
    assert isinstance(_Held(value=1), _Held[int])


class _Taking[T](State):
    take: Callable[[T], None]


def test_a_bool_taking_variant_and_an_int_taking_one_are_unrelated() -> None:
    assert not issubclass(_Taking[int], _Taking[bool])
    assert not issubclass(_Taking[bool], _Taking[int])
    assert issubclass(_Taking[int | None], _Taking[int])


@pytest.mark.parametrize(
    "held",
    [
        pytest.param(lambda: _Held[bool](value=True), id="specialized"),
        pytest.param(lambda: _Held(value=True), id="unspecialized"),
        pytest.param(lambda: {"value": True}, id="mapping"),
    ],
)
def test_an_int_attribute_refuses_a_bool_however_it_is_held(held: Callable[[], Any]) -> None:
    with pytest.raises(ValidationError):
        _HoldingInt(held=held())


def test_what_an_int_variant_accepts_reads_back_from_json() -> None:
    holding = _HoldingInt(held=_Held(value=1))
    assert _HoldingInt.from_json(holding.to_json()).to_json() == holding.to_json()
