import enum
import json
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Annotated, Any, Literal, override
from uuid import UUID

import pytest

from haiway import Missing, State, Validator
from haiway.attributes.validation import ValidationError
from haiway.types.basic import basic_key


class Mode(enum.StrEnum):
    FAST = "fast"
    SLOW = "slow"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Raw(State):
    identifier: UUID
    created: datetime
    day: date
    clock: time
    location: Path
    mode: Mode
    level: Level


RAW: dict[str, Any] = {
    "identifier": "00000000-0000-0000-0000-000000000001",
    "created": "2026-01-02T03:04:05+00:00",
    "day": "2026-01-02",
    "clock": "03:04:05",
    "location": "/tmp/file",
    "mode": "slow",
    "level": 2,
}


def test_raw_spellings_are_converted_to_the_types() -> None:
    raw = Raw.validate(RAW)

    assert raw.identifier == UUID(int=1)
    assert raw.created == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert raw.day == date(2026, 1, 2)
    assert raw.clock == time(3, 4, 5)
    assert raw.location == Path("/tmp/file")
    assert raw.mode is Mode.SLOW
    assert raw.level is Level.HIGH


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("identifier", "not-a-uuid"),
        ("created", "yesterday"),
        ("day", "02.01.2026"),
        ("clock", "late"),
        ("mode", "medium"),
        ("level", 3),
    ],
)
def test_raw_spellings_which_do_not_convert_are_reported_by_the_annotation(
    key: str,
    value: object,
) -> None:
    with pytest.raises(ValidationError, match=key):
        Raw.validate({**RAW, key: value})


def test_integer_enum_is_also_read_by_name() -> None:
    assert Raw.validate({**RAW, "level": "HIGH"}).level is Level.HIGH


def test_optional_raw_spelling_is_converted_and_none_is_kept() -> None:
    class Optional(State):
        created: datetime | None = None

    assert Optional.validate({"created": "2026-01-02T03:04:05"}).created == datetime(
        2026, 1, 2, 3, 4, 5
    )
    assert Optional.validate({"created": None}).created is None
    assert Optional().created is None


# literals


class Choice(State):
    mode: Literal["fast", "slow"]
    number: Literal[1, 2] = 1


def test_literal_accepts_its_values_only() -> None:
    assert Choice(mode="fast").mode == "fast"
    assert Choice(mode="slow", number=2).number == 2

    with pytest.raises(ValidationError):
        Choice(mode="medium")  # ty: ignore[invalid-argument-type]

    with pytest.raises(ValidationError):
        Choice(mode="fast", number=3)  # ty: ignore[invalid-argument-type]


# sets


class Tagged(State):
    tags: Set[str]
    levels: frozenset[int] = frozenset()


def test_set_is_coerced_to_a_frozenset() -> None:
    tagged = Tagged(tags=["a", "b", "a"], levels={1, 2})  # ty: ignore[invalid-argument-type]

    assert tagged.tags == frozenset({"a", "b"})
    assert isinstance(tagged.tags, frozenset)
    assert tagged.levels == frozenset({1, 2})

    assert Tagged(tags=frozenset({"x"})).tags == frozenset({"x"})


def test_set_elements_are_validated() -> None:
    with pytest.raises(ValidationError):
        Tagged(tags=["a", 1])  # ty: ignore[invalid-argument-type]


# unions of what is accepted as it is


class Mixed(State):
    value: int | str
    number: float | int = 0
    flag: bool | int = False
    stamp: datetime | str | None = None


def test_union_keeps_the_type_a_value_already_has() -> None:
    mixed = Mixed(value="7", number=3, flag=1, stamp="2026-01-02")

    assert mixed.value == "7"
    assert type(mixed.number) is int
    assert type(mixed.flag) is int
    assert mixed.stamp == "2026-01-02"  # a str is a str, it is not read as a datetime


def test_union_tells_a_bool_from_an_int() -> None:
    assert Mixed(value=1, flag=True).flag is True
    assert type(Mixed(value=1, flag=0).flag) is int


def test_union_takes_what_one_of_its_alternatives_accepts() -> None:
    assert Mixed(value=1, number=2.5).number == 2.5
    assert Mixed(value=1, stamp=datetime(2026, 1, 2)).stamp == datetime(2026, 1, 2)
    assert Mixed(value=1, stamp=None).stamp is None

    with pytest.raises(ValidationError):
        Mixed(value=object())  # ty: ignore[invalid-argument-type]


def test_union_with_missing() -> None:
    class Maybe(State):
        value: int | str | Missing

    assert Maybe(value=1).value == 1
    assert Maybe(value="x").value == "x"


def test_constant_default_does_not_run_user_callables_when_the_class_is_defined() -> None:
    calls: list[Any] = []

    def validate(value: object) -> object:
        calls.append(value)
        return value

    class Defaulted(State):
        value: Annotated[int, Validator(validate)] = 1

    assert calls == []
    assert Defaulted().value == 1
    assert calls == [1]


def test_optional_attribute_accepts_none_and_missing_by_identity() -> None:
    class Optional(State):
        a: int | None
        b: str | Missing

    value = Optional(a=None, b=Missing)
    assert value.a is None
    assert value.to_mapping() == {"a": None}


def test_optional_sequence_with_a_cached_none_default_still_coerces_input() -> None:
    class Shared(State):
        items: list[int] | None = None

    assert Shared().items is None
    assert Shared(items=[1, 2]).items == (1, 2)  # coerced to an immutable tuple, as in Python


INT_KEYS: tuple[int, ...] = (0, 1, -1, 2**63 - 1, -(2**63), 2**64, -(2**100))


class _IntKeyed(State):
    values: dict[int, int]


@pytest.mark.parametrize("key", INT_KEYS)
def test_int_keys_are_spelled_as_basic_key_spells_them(key: int) -> None:
    # the native spelling of an int key is the one basic_key gives
    assert _IntKeyed(values={key: 1}).to_basic_object() == {"values": {basic_key(key): 1}}


class _Color(enum.StrEnum):
    RED = "red"
    GREEN = "green"


class _Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class _Lenient(enum.StrEnum):
    KNOWN = "known"

    @classmethod
    @override
    def _missing_(cls, value: object) -> object:
        return cls.KNOWN if isinstance(value, str) and value.upper() == "KNOWN" else None


class _Enums(State):
    color: _Color
    level: _Level
    lenient: _Lenient


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"color": "red", "level": 2, "lenient": "known"}, (_Color.RED, _Level.HIGH)),
        ({"color": "GREEN", "level": "LOW", "lenient": "KNOWN"}, (_Color.GREEN, _Level.LOW)),
        ({"color": _Color.RED, "level": "HIGH", "lenient": "known"}, (_Color.RED, _Level.HIGH)),
    ],
)
def test_enum_members_by_value_name_and_missing(
    given: dict[str, Any],
    expected: tuple[_Color, _Level],
) -> None:
    enums: _Enums = _Enums.from_mapping(given)
    assert (enums.color, enums.level) == expected
    assert enums.color is expected[0]
    assert enums.lenient is _Lenient.KNOWN  # _missing_ still decides a value not found


@pytest.mark.parametrize(
    "given",
    [
        {"color": "blue", "level": 1, "lenient": "known"},
        {"color": "red", "level": 3, "lenient": "known"},
        {"color": "red", "level": 1, "lenient": "other"},
    ],
)
def test_enum_rejects_unknown_values(given: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _Enums.from_mapping(given)


class _Inner(State):
    value: int


class _Outer(State):
    inner: _Inner | None
    items: tuple[_Inner, ...] = ()


def test_states_from_dicts_through_unions_and_sequences() -> None:
    outer: _Outer = _Outer.from_mapping({"inner": {"value": 1}, "items": [{"value": 2}]})
    assert outer.inner == _Inner(value=1)
    assert outer.items == (_Inner(value=2),)
    assert _Outer.from_mapping({"inner": None}).inner is None


class _Overriding(State):
    value: int

    @override
    def to_mapping(self, recursive: bool = True) -> Mapping[str, Any]:
        return {"overridden": True}


class _Nesting(State):
    nested: Any


@pytest.mark.parametrize(
    "container",
    (
        lambda leaf: (leaf,),
        lambda leaf: [leaf],
        lambda leaf: {leaf},
        lambda leaf: frozenset((leaf,)),
        lambda leaf: {"key": leaf},
    ),
    ids=("tuple", "list", "set", "frozenset", "mapping"),
)
def test_nested_state_converts_the_same_in_every_container(
    container: Callable[[_Overriding], object],
) -> None:
    # the extension converts a State, an override of `to_mapping` included, in one way
    # whichever container holds it - the ones it walks itself and the ones it hands over
    converted: Any = _Nesting(nested=container(_Overriding(value=1))).to_mapping()["nested"]

    assert converted in ([{"value": 1}], {"key": {"value": 1}})


class _AnyKeyed(State):
    values: Any


_KEYS: tuple[Any, ...] = (
    1,
    -(2**70),
    True,
    False,
    None,
    1.5,
    float("inf"),
    float("-inf"),
    float("nan"),
    _Level.HIGH,
    _Color.RED,
    UUID(int=1),
    Path("/tmp/key"),
    datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    date(2026, 1, 2),
    time(3, 4, 5),
    "text",
)


class _Encoder(json.JSONEncoder):
    pass


@pytest.mark.parametrize("key", _KEYS, ids=repr)
def test_every_kind_of_key_is_spelled_the_same_by_each_conversion(key: object) -> None:
    holder = _AnyKeyed(values={key: 1})
    spelled: object = basic_key(key)

    basic: Any = holder.to_basic_object()
    assert tuple(basic["values"]) == (spelled,)
    assert tuple(json.loads(holder.to_json())["values"]) == (spelled,)
    # written by the encoder of the standard library from the basic object
    assert tuple(json.loads(holder.to_json(indent=2))["values"]) == (spelled,)
    assert tuple(json.loads(holder.to_json(encoder_class=_Encoder))["values"]) == (spelled,)
    # within a container which is converted by the fallback of the extension
    nested = _AnyKeyed(values={"inner": ({key: 1},)})
    nested_basic: Any = nested.to_basic_object()
    assert tuple(nested_basic["values"]["inner"][0]) == (spelled,)
    # the fallback of Python, which no value of a `State` reaches natively
    fallback_basic: Any = _dataclass_keyed({key: 1}).to_basic_object()
    assert tuple(fallback_basic["values"]["values"]) == (spelled,)


@dataclass(frozen=True)
class _KeyedDataclass:
    values: Any


def _dataclass_keyed(values: Mapping[Any, Any]) -> _AnyKeyed:
    return _AnyKeyed(values=_KeyedDataclass(values=values))


@pytest.mark.parametrize(
    "keys",
    (
        {1: "a", "1": "b"},
        {True: "a", "true": "b"},
        {None: "a", "null": "b"},
        {1.5: "a", "1.5": "b"},
        {float("inf"): "a", "inf": "b"},
        {_Level.LOW: "a", "1": "b"},
    ),
    ids=repr,
)
def test_keys_spelled_alike_collide_in_each_conversion(keys: Mapping[Any, Any]) -> None:
    for holder in (
        _AnyKeyed(values=keys),
        _AnyKeyed(values=({"k": keys},)),
        _dataclass_keyed(keys),
    ):
        with pytest.raises(ValueError, match="same once spelled"):
            holder.to_basic_object()

        with pytest.raises(ValueError):
            holder.to_json()
