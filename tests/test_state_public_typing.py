from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import asynccontextmanager
from copy import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from importlib import import_module
from importlib.util import find_spec
from inspect import getsource
from pathlib import Path
from pkgutil import walk_packages
from typing import Annotated, Final, Literal, assert_type, final
from uuid import UUID

from pytest import mark

import haiway
from haiway import (
    AttributeRequirement,
    BasicValue,
    ConvertibleValue,
    Default,
    DefaultEnv,
    DefaultFactory,
    Meta,
    Missing,
    Specification,
    State,
    TypeSpecification,
    Validator,
    Verifier,
    ctx,
)
from haiway.context import Disposable
from tests.specifications import node_at


@final
class Address(State):
    city: str
    lines: Sequence[str] = ()


@final
class Person(State):
    name: str
    address: Address
    age: int | Missing = Missing
    tags: Sequence[str] = DefaultFactory(tuple, ("a", "b"))
    level: int = Default(factory=lambda: 1)
    score: float = Default(0.5)
    home: str = DefaultEnv("HAIWAY_TYPING_HOME", fallback="home")


@final
class Box[Content](State):
    content: Content
    label: str = "box"


@final
class Holder[Content](State):
    content: Final[Content]


@mark.asyncio
async def test_states_keep_their_types() -> None:
    person: Person = Person(name="Ada", address=Address(city="London"))
    assert assert_type(person.name, str) == "Ada"
    assert assert_type(person.address.lines, Sequence[str]) == ()
    assert assert_type(person.age, int | Missing) is Missing
    assert assert_type(person.updating(name="Eve"), Person).name == "Eve"
    assert assert_type(Person.from_mapping(person.to_mapping()), Person) == person
    assert assert_type(Person.from_json(person.to_json()), Person) == person
    async with ctx.scope("typing", person):
        assert assert_type(ctx.state(Person), Person) is person
        assert assert_type(ctx.state(Person).address.city, str) == "London"
        assert assert_type(ctx.contains_state(Person), bool)


def test_generic_states_keep_their_arguments() -> None:
    box: Box[int] = Box[int](content=1)
    assert assert_type(box.content, int) == 1
    assert assert_type(box.updating(content=2), Box[int]).content == 2
    assert assert_type(box.updating(label="b").label, str) == "b"
    assert assert_type(Box(content="a").content, str) == "a"


def test_generic_states_are_covariant_through_final_attributes() -> None:
    address: Address = Address(city="London")
    # ty takes a frozen dataclass-like generic as invariant since Python 3.13 (ty#2666)
    _: Box[State] = Box[Address](content=address)  # ty: ignore[invalid-assignment]
    held: Holder[State] = Holder[Address](content=address)
    assert held.content is address


def test_states_match_by_position() -> None:
    match Address(city="London"):
        case Address(city, lines):
            assert (city, lines) == ("London", ())

        case _:  # attributes matched by position are not proven exhaustive
            raise AssertionError("not matched")


def test_paths_and_requirements_keep_their_types() -> None:
    person: Person = Person(name="Ada", address=Address(city="London"))
    assert_type(Person._.name, str)
    assert_type(Person._.address.city, str)
    assert_type(Person._.address.lines[0], str)
    requirement: AttributeRequirement[Person] = AttributeRequirement[Person].equal(
        "Ada",
        Person._.name,
    )
    assert assert_type(requirement.check(person), bool)


def refuses_wrong_attributes(
    person: Person,
    box: Box[int],
) -> None:
    # negative controls: what a State is made of is checked by name and by type
    Person(name="Ada")  # ty: ignore[missing-argument]
    Address(city=1)  # ty: ignore[invalid-argument-type]
    Address(city="London", country="UK")  # ty: ignore[unknown-argument]
    Box[int](content="a")  # ty: ignore[invalid-argument-type]
    person.name = "Eve"  # ty: ignore[invalid-assignment]
    _: str = box.content  # ty: ignore[invalid-assignment]


def defaults_have_the_type_of_their_value(
    count: int,
) -> None:
    assert_type(Default(count), int)
    assert_type(Default(factory=dict[str, int]), dict[str, int])
    assert_type(DefaultEnv("A", required=True), str)
    assert_type(DefaultEnv("A", mapping=int, required=True), int)
    assert_type(DefaultEnv("A", mapping=int, fallback=None), int | None)


def positive(number: int) -> int:
    assert number > 0
    return number


def test_validation_takes_callables_whatever_their_parameter_is_named() -> None:
    assert Verifier(positive).verifier(1) == 1
    assert Verifier[int](lambda number: number).verifier(1) == 1
    assert Validator(positive).validator(1) == 1
    assert Validator(str.strip).validator(" a ") == "a"
    # negative control: a callable of two arguments is not one of a value
    Verifier(pow)  # ty: ignore[invalid-argument-type]


@asynccontextmanager
async def address_resource() -> AsyncGenerator[Address]:
    yield Address(city="London")


@mark.asyncio
async def test_generator_context_managers_are_disposables() -> None:
    disposable: Disposable = address_resource()
    async with ctx.scope("typing", disposables=(disposable, address_resource())):
        assert assert_type(ctx.state(Address), Address).city == "London"


@final
class Limited(State):
    total: Annotated[int, Specification({"type": "integer", "minimum": 0})]


@mark.parametrize(
    "specification",
    [
        {"type": "integer", "minimum": 0, "maximum": 10, "multipleOf": 2},
        {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1.5, "multipleOf": 0.5},
        {"type": "string", "minLength": 1, "maxLength": 9, "pattern": "^a"},
        {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 1},
        {"type": "array", "uniqueItems": True, "maxItems": 9},
        {"type": "object", "additionalProperties": True, "minProperties": 1, "maxProperties": 9},
        {"type": ["integer", "null"], "minimum": 0},
    ],
)
def test_specification_is_used_with_its_constraints(specification: TypeSpecification) -> None:
    assert Specification(specification).specification == specification


def test_specification_of_attribute_keeps_its_constraints() -> None:
    schema: TypeSpecification | None = Limited.__SPECIFICATION__
    assert node_at(schema, "properties", "total") == {"type": "integer", "minimum": 0}


def specification_constraints_are_checked() -> None:
    _: TypeSpecification
    _ = {"type": "integer", "minimum": 0, "maximum": 1.5, "multipleOf": 2}
    _ = {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 1.5}
    _ = {"type": "string", "minLength": 1, "maxLength": 9, "pattern": "^a"}
    _ = {"type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True}
    _ = {"type": "object", "additionalProperties": True, "minProperties": 1, "maxProperties": 9}
    _ = {"type": ["integer", "null"], "minimum": 0}
    # negative controls: a misspelled keyword, one of another type and a wrong value
    _ = {"type": "integer", "minimun": 0}  # ty: ignore[invalid-assignment]
    _ = {"type": "integer", "minLength": 1}  # ty: ignore[invalid-assignment]
    _ = {"type": "string", "minLength": "1"}  # ty: ignore[invalid-assignment]
    _ = {"type": "array", "items": {"type": "integer", "minimun": 0}}  # ty: ignore[invalid-assignment]
    Specification({"type": "integer", "minimun": 0})  # ty: ignore[invalid-argument-type]


class Color(StrEnum):
    RED = "red"


class Plain(Enum):
    FIRST = 1


def test_meta_is_typed_as_taking_what_it_converts() -> None:
    identifier: UUID = UUID(int=1)
    created: datetime = datetime(2026, 1, 2, tzinfo=UTC)
    values: dict[str, ConvertibleValue] = {
        "identifier": identifier,
        "created": created,
        "date": date(2026, 1, 2),
        "time": time(1, 2),
        "duration": timedelta(seconds=1),
        "path": Path("a/b"),
        "bytes": b"a",
        "bytearray": bytearray(b"a"),
        "memoryview": memoryview(b"a"),
        "enum": Color.RED,
        "list": [created, [identifier]],
        "set": {identifier},
        "values": {"a": created}.values(),
        "iterator": iter((created,)),
        "keyed": {Color.RED: 1, identifier: {created: identifier}},
        "none": None,
    }
    meta: Meta = assert_type(Meta.of(values), Meta)
    encoded: str = "2026-01-02T00:00:00+00:00"
    assert meta == {
        "identifier": str(identifier),
        "created": encoded,
        "date": "2026-01-02",
        "time": "01:02:00",
        "duration": "PT1S",
        "path": "a/b",
        "bytes": "YQ==",
        "bytearray": "YQ==",
        "memoryview": "YQ==",
        "enum": "red",
        "list": (encoded, (str(identifier),)),
        "set": (str(identifier),),
        "values": (encoded,),
        "iterator": (encoded,),
        "keyed": {"red": 1, str(identifier): {encoded: str(identifier)}},
        "none": None,
    }
    expected: Meta = Meta.of({"created": encoded})
    assert Meta.of({"created": created}) == expected
    assert Meta.of(created=created) == expected
    assert Meta.from_mapping({"created": created}) == expected
    assert Meta.empty.merged_with({"created": created}) == expected
    assert Meta.empty.updating(created=created) == expected
    assert replace(Meta.empty, created=created) == expected
    # what it holds is still a basic value
    assert assert_type(expected["created"], BasicValue) == encoded


def meta_refuses_what_it_does_not_convert(
    basic: BasicValue,
    meta: Meta,
) -> None:
    _: ConvertibleValue = basic
    # negative controls: values without a basic spelling, also within what is converted
    Meta.of({"value": Decimal(1)})  # ty: ignore[invalid-argument-type]
    Meta.of(value=Plain.FIRST)  # ty: ignore[invalid-argument-type]
    Meta.from_mapping({"value": object()})  # ty: ignore[invalid-argument-type]
    Meta.from_mapping({"value": {"nested": object()}})  # ty: ignore[invalid-argument-type]
    Meta.from_mapping({"value": [Decimal(1)]})  # ty: ignore[invalid-argument-type]
    Meta.from_mapping({1: "value"})  # ty: ignore[invalid-argument-type]
    meta.merged_with({"value": Decimal(1)})  # ty: ignore[invalid-argument-type]
    meta.updating(value=Decimal(1))  # ty: ignore[invalid-argument-type]


def missing_is_told_apart(
    value: int | Missing,
) -> int | Literal["none"]:
    if value is Missing:
        assert_type(value, Missing)
        return "none"

    return assert_type(value, int)


def _declaring_states() -> Iterator[type[State]]:
    for module in walk_packages(haiway.__path__, prefix="haiway."):
        # the exporter needs grpcio, which has no free-threaded build to install
        if module.name == "haiway.opentelemetry" and find_spec("grpc") is None:
            continue

        for value in vars(import_module(module.name)).values():
            if (
                isinstance(value, type)
                and issubclass(value, State)
                and value.__module__ == module.name
                and value.__FIELDS__
            ):
                yield value


def test_states_declaring_attributes_are_final() -> None:
    # the runtime refuses to inherit from these, `@final` lets a type checker tell as much.
    # read from the source, as a State refuses the `__final__` the decorator would leave
    states: Sequence[type[State]] = tuple(_declaring_states())
    assert states
    assert [
        state.__qualname__
        for state in states
        if "@final" not in getsource(state).partition("class ")[0]
    ] == []
