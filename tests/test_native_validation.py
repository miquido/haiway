import inspect
import operator
import os
import random
import subprocess  # nosec: B404
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from datetime import date, datetime, time, timedelta
from enum import IntEnum, StrEnum
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Concatenate, Literal, NotRequired, TypedDict, get_origin
from uuid import UUID

import pytest
from pytest import param

from haiway import BasicValue, Map, Meta, State, ValidationError, Validator, Verifier
from haiway._native import nstruct
from haiway.attributes.function import Function

# Every kind of annotation is validated natively - what each accepts and converts, and
# the error each raises, is what the annotations have always done in Python.


class Mode(StrEnum):
    FAST = "fast"
    SLOW = "slow"


class Level(IntEnum):
    LOW = 1
    HIGH = 2


class Inner(State):
    x: int


class Settings(TypedDict):
    a: int
    b: NotRequired[str]


class Thing:
    pass


class Selfish(State):
    value: int

    @classmethod
    def validate(cls, value: Any) -> Selfish:
        if isinstance(value, int):
            return cls(value=value * 2)

        return super().validate(value)


def _halve(value: Any) -> Any:
    return value // 2 if isinstance(value, int) else value


def _positive(value: int) -> int:
    if value <= 0:
        raise ValueError("not positive")

    return value


type Tree = int | Sequence[Tree]


class Holder[Value](State):
    value: Value


def _holder(annotation: Any) -> type[State]:
    if get_origin(annotation) is not Annotated:
        return Holder[annotation]

    # Annotated is the whole of the annotation of an attribute - a generic argument
    # could not be one
    class Held(State):
        value: annotation  # pyright: ignore[reportInvalidTypeForm]

    return Held


ACCEPTED: list[tuple[Any, Any, Any]] = [
    (int, 3, 3),
    (int, 3.0, 3),
    (float, 3, 3.0),
    (float, 1.5, 1.5),
    (bool, 1, True),
    (bool, 0, False),
    (bool, "TRUE", True),
    (bool, "false", False),
    (bytes, "aGk=", b"hi"),
    (UUID, "12345678-1234-5678-1234-567812345678", UUID("12345678-1234-5678-1234-567812345678")),
    (datetime, "2024-01-02T03:04:05", datetime(2024, 1, 2, 3, 4, 5)),
    (date, "2024-01-02", date(2024, 1, 2)),
    (time, "03:04:05", time(3, 4, 5)),
    (timedelta, "PT1H", timedelta(hours=1)),
    (Path, "a/b", Path("a/b")),
    (Mode, "fast", Mode.FAST),
    (Mode, "SLOW", Mode.SLOW),
    (Level, 1, Level.LOW),
    (Level, "HIGH", Level.HIGH),
    (Level, 1, Level.LOW),
    (Literal["a", "b"], "a", "a"),
    (Sequence[int], [1.0, 2], (1, 2)),
    (Sequence[int], (1, 2), (1, 2)),
    (tuple[int, str], [1, "a"], (1, "a")),
    (Set[int], [1, 1, 2], frozenset({1, 2})),
    (Mapping[str, int], {"a": 1.0}, Map({"a": 1})),
    (Mapping[str, int], Map({"a": 1}), Map({"a": 1})),
    (int | None, None, None),
    (int | None, 3.0, 3),
    (str | float | int, 3, 3),
    (Settings, {"a": 1.0}, Map({"a": 1})),
    (Settings, {"a": 1, "b": "x"}, Map({"a": 1, "b": "x"})),
    (Inner, {"x": 1.0}, Inner(x=1)),
    (Selfish, 2, Selfish(value=4)),
    (Meta, {"kind": "x"}, Meta.of(kind="x")),
    (Annotated[int, Validator(_halve)], 4, 2),
    (Annotated[int, Verifier(_positive)], 1, 1),
    (Tree, [1, [2, [3]]], (1, (2, (3,)))),
    (Holder[int], {"value": 1.0}, Holder[int](value=1)),
]


@pytest.mark.parametrize(("annotation", "value", "expected"), ACCEPTED)
def test_accepted_values_are_converted_the_same(annotation: Any, value: Any, expected: Any) -> None:
    holder = _holder(annotation)
    validated = holder(value=value).value  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]
    assert validated == expected
    assert type(validated) is type(expected)


REFUSED: list[tuple[Any, Any, str]] = [
    (int, True, ".value failed: 'bool' is not matching expected type of 'int'"),
    (int, "x", ".value failed: 'str' is not matching expected type of 'int'"),
    (int, 1.5, ".value failed: 'float' is not matching expected type of 'int'"),
    (float, "x", ".value failed: 'str' is not matching expected type of 'float'"),
    (
        bool,
        "no",
        ".value failed: 'str' value is not matching any of expected values [True, False]",
    ),
    (bool, 2.5, ".value failed: 'float' is not matching expected type of 'bool'"),
    (str, 1, ".value failed: 'int' is not matching expected type of 'str'"),
    (
        bytes,
        "!!",
        ".value failed: 'str' value is not matching expected base64 format for 'bytes'",
    ),
    (UUID, "nope", ".value failed: 'str' value is not matching expected format of 'UUID'"),
    (
        datetime,
        "nope",
        ".value failed: 'str' value is not matching expected ISO format for 'datetime'",
    ),
    (date, "nope", ".value failed: 'str' value is not matching expected ISO format for 'date'"),
    (time, "nope", ".value failed: 'str' value is not matching expected ISO format for 'time'"),
    (
        timedelta,
        "nope",
        ".value failed: 'str' value is not matching expected ISO 8601 duration format"
        " for 'timedelta'",
    ),
    (Path, 1, ".value failed: 'int' is not matching expected type of 'Path'"),
    (
        Mode,
        "nope",
        ".value failed: 'str' is not matching any of expected Mode values [fast, slow]",
    ),
    (Mode, 1, f".value failed: 'int' is not matching expected type of '{Mode}'"),
    (
        Level,
        9,
        ".value failed: 'int' is not matching any of expected Level values [1, 2]",
    ),
    (
        Level,
        "9",
        ".value failed: 'str' is not matching any of expected Level members [LOW, HIGH]",
    ),
    (
        Literal["a", "b"],
        "c",
        ".value failed: 'str' is not matching any of expected literal values ['a', 'b']",
    ),
    (Sequence[int], "abc", ".value failed: 'str' is not matching expected type of 'Sequence'"),
    (
        Sequence[int],
        [1, "x"],
        ".value[1] failed: 'str' is not matching expected type of 'int'",
    ),
    (
        tuple[int, str],
        [1],
        ".value failed: 'list' of length 1 does not match expected tuple length 2",
    ),
    (Set[int], 1, ".value failed: 'int' is not matching expected type of 'Set'"),
    (Mapping[str, int], 1, ".value failed: 'int' is not matching expected type of 'Mapping'"),
    (
        Mapping[str, int],
        {1: 1},
        ".value[1] failed: 'int' is not matching expected type of 'str'",
    ),
    (
        Mapping[str, int],
        {"a": "x"},
        ".value[a] failed: 'str' is not matching expected type of 'int'",
    ),
    (Settings, {}, '.value["a"] failed: "Value for \'a\' is required"'),
    (
        Settings,
        {"a": "x"},
        ".value[\"a\"] failed: 'str' is not matching expected type of 'int'",
    ),
    (Settings, 1, f".value failed: 'int' is not matching expected type of '{Settings}'"),
    (Inner, {"x": "y"}, ".value.x failed: 'str' is not matching expected type of 'int'"),
    (Inner, 1, f".value failed: 'int' is not matching expected type of '{Inner}'"),
    (Meta, 1, ".value failed: 'int' is not matching expected type of 'Meta'"),
    (Callable[[], None], 1, ".value failed: 'int' is not matching expected function type"),
    (Thing, 1, f".value failed: 'int' is not matching expected type of '{Thing}'"),
    (Annotated[int, Verifier(_positive)], 0, ".value failed: not positive"),
    (
        Tree,
        [1, ["x"]],
        ".value failed: 'list' is not matching any of the allowed alternatives:"
        " int | Sequence (2 sub-exceptions)",
    ),
]


@pytest.mark.parametrize(("annotation", "value", "message"), REFUSED)
def test_refused_values_raise_the_same_error(annotation: Any, value: Any, message: str) -> None:
    holder = _holder(annotation)
    with pytest.raises(ValidationError) as exc:
        holder(value=value)  # pyright: ignore[reportCallIssue]

    assert str(exc.value) == f"Validation of {message}"


def test_union_failure_collects_every_alternative() -> None:
    holder = _holder(int | None)
    with pytest.raises(ValidationError) as exc:
        holder(value="x")  # pyright: ignore[reportCallIssue]

    cause = exc.value.cause
    assert isinstance(cause, ExceptionGroup)
    assert str(cause).startswith(
        "'str' is not matching any of the allowed alternatives: int | None"
    )
    assert len(cause.exceptions) == 2


def test_union_attempts_each_alternative_once() -> None:
    # the first pass validates what the value already matches - the second one leaves it
    # out, so the code of the user runs once, and fails into a single error
    calls: list[int] = []

    def rejecting(value: int) -> int:
        calls.append(value)
        raise ValueError("rejected")

    class Rejecting(TypedDict):
        value: Annotated[int, Verifier(rejecting)]

    holder = _holder(Rejecting | str)
    with pytest.raises(ValidationError) as exc:
        holder(value={"value": 1})  # pyright: ignore[reportCallIssue]

    assert calls == [1]
    cause = exc.value.cause
    assert isinstance(cause, ExceptionGroup)
    assert len(cause.exceptions) == 2


class _OptionalFloat(TypedDict):
    x: NotRequired[float]


def test_typed_dict_with_an_optional_key_not_matching_is_not_matched_by_a_union() -> None:
    # a key which is not required, but given with a value it would convert, makes the
    # TypedDict convert the value - an alternative taking it as it is wins
    validated: Any = Holder[_OptionalFloat | Mapping[str, int]](value={"x": 1}).value
    assert validated == {"x": 1}
    assert type(validated["x"]) is int
    spec = Holder[_OptionalFloat].__FIELDS__[0].spec
    assert not nstruct.check(spec, {"x": 1})
    assert nstruct.check(spec, {"x": 1.0})
    assert nstruct.check(spec, {})


class _PairsAsLists(Mapping[str, int]):
    # a mapping of the user may spell its items as anything - it is read through its keys
    def __getitem__(self, key: str) -> int:
        return {"a": 1}[key]

    def __iter__(self) -> Iterator[str]:
        return iter(("a",))

    def __len__(self) -> int:
        return 1

    def items(self) -> Any:
        return [["a", 1]]


@pytest.mark.parametrize(
    "annotation",
    [Mapping[str, int], Mapping[str, int] | int],
    ids=["mapping", "union"],
)
def test_mapping_is_read_through_its_keys_rather_than_its_items(annotation: Any) -> None:
    holder = _holder(annotation)
    assert dict(holder(value=_PairsAsLists()).value) == {"a": 1}  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]


@pytest.mark.parametrize(
    ("kind", "error"),
    [(99, ValueError), (-1, ValueError), (1 << 70, OverflowError)],
    ids=["unknown", "negative", "overflowing"],
)
def test_specs_of_kinds_the_module_does_not_have_are_refused(
    kind: int,
    error: type[Exception],
) -> None:
    with pytest.raises(error):
        nstruct.compile_spec((kind, None, None, None, None, None, ()))


def test_validator_sees_the_raw_value_before_the_annotation() -> None:
    seen: list[Any] = []

    def recording(value: Any) -> Any:
        seen.append(value)
        return value

    holder = _holder(Annotated[int, Validator(recording)])
    assert holder(value=3.0).value == 3  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]
    assert seen == [3.0]


def test_mapping_validation_accepts_the_mapping_it_was_given() -> None:
    holder = _holder(Mapping[str, int])
    given = Map({"a": 1})
    assert holder(value=given).value is given  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]


def test_frozenset_validation_accepts_the_set_it_was_given() -> None:
    holder = _holder(Set[int])
    given = frozenset({1, 2})
    assert holder(value=given).value is given  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]


def test_function_arguments_validate_the_same() -> None:
    def add(value: int, other: Sequence[int] = ()) -> int:
        return value + sum(other)

    function = Function(add)
    assert function(3.0, [1.0, 2]) == 6  # pyright: ignore[reportArgumentType]

    with pytest.raises(ValidationError) as exc:
        function("x")  # pyright: ignore[reportArgumentType]

    assert str(exc.value) == (
        "Validation of .value failed: 'str' is not matching expected type of 'int'"
    )


@pytest.mark.parametrize(
    ("annotation", "given", "expected"),
    [
        (Set[int], frozenset({1.0, 2.0}), frozenset({1, 2})),
        (
            Set[UUID],
            frozenset({"12345678-1234-5678-1234-567812345678"}),
            frozenset({UUID("12345678-1234-5678-1234-567812345678")}),
        ),
        (Set[Mode], frozenset({"fast"}), frozenset({Mode.FAST})),
        (Set[int], {3.0}, frozenset({3})),
    ],
)
def test_set_elements_are_converted_whatever_set_holds_them(
    annotation: Any,
    given: Any,
    expected: Any,
) -> None:
    validated = _holder(annotation)(value=given).value  # pyright: ignore[reportCallIssue, reportAttributeAccessIssue]
    assert validated == expected
    assert all(type(element) is type(next(iter(expected))) for element in validated)


def _two(first: int, second: str) -> None: ...
def _three(first: int, second: str, third: bytes) -> None: ...
def _three_defaulted(first: int, second: str, third: bytes = b"") -> None: ...
def _one(first: int) -> None: ...
def _variadic(*arguments: Any) -> None: ...
def _keyword_required(first: int, second: str, *, third: bytes) -> None: ...
def _keyword_defaulted(first: int, second: str, *, third: bytes = b"") -> None: ...


class _Callee:
    def two(self, first: int, second: str) -> None: ...
    def one(self, first: int) -> None: ...
    def __call__(self, first: int, second: str) -> None: ...


class _Constructed:
    def __init__(self, first: int, second: str) -> None: ...


TAKING_TWO: list[tuple[str, Any, bool]] = [
    ("function", _two, True),
    ("lambda", lambda first, second: None, True),  # pyright: ignore[reportUnknownLambdaType]
    ("too many", _three, False),
    ("defaulted", _three_defaulted, True),
    ("too few", _one, False),
    ("variadic", _variadic, True),
    ("required keyword", _keyword_required, False),
    ("defaulted keyword", _keyword_defaulted, True),
    ("bound method", _Callee().two, True),
    ("bound method, too few", _Callee().one, False),
    ("object", _Callee(), True),
    ("class", _Constructed, True),
    ("partial", partial(_three, 1), True),
    ("partial, too few", partial(_two, 1), False),
    ("builtin without a signature", print, True),
]


@pytest.mark.parametrize(
    ("value", "accepted"),
    [param(value, accepted, id=name) for name, value, accepted in TAKING_TWO],
)
def test_function_values_have_to_take_their_arguments(value: Any, accepted: bool) -> None:
    holder = _holder(Callable[[int, str], None])
    if accepted:
        assert holder(value=value).value is value  # pyright: ignore[reportCallIssue]
        return

    with pytest.raises(ValidationError) as exc:
        holder(value=value)  # pyright: ignore[reportCallIssue]

    assert str(exc.value).endswith("it can't be called with 2 positional arguments")


@pytest.mark.parametrize(
    ("annotation", "value", "accepted"),
    [
        param(Callable[..., None], _one, True, id="anything goes"),
        param(Callable[Concatenate[int, ...], None], _three, True, id="more may follow"),
        param(Callable[Concatenate[int, ...], None], _one, True, id="first taken"),
        param(Callable[Concatenate[int, str, ...], None], _one, False, id="first only taken"),
        param(Callable[[], None], _one, False, id="nothing given"),
        param(Callable[[], None], lambda: None, True, id="nothing taken"),
    ],
)
def test_function_values_take_what_the_annotation_tells(
    annotation: Any,
    value: Any,
    accepted: bool,
) -> None:
    holder = _holder(annotation)
    if accepted:
        assert holder(value=value).value is value  # pyright: ignore[reportCallIssue]

    else:
        with pytest.raises(ValidationError):
            holder(value=value)  # pyright: ignore[reportCallIssue]


def test_union_tells_functions_apart_by_their_arguments() -> None:
    def defaulted(value: str = "") -> str:
        return value

    holder = _holder(Callable[[int, int], int] | Callable[[str], str])
    assert holder(value=_one).value is _one  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError):
        holder(value=_three)  # pyright: ignore[reportCallIssue]

    assert holder(value=defaulted).value is defaulted  # pyright: ignore[reportCallIssue]


def test_replaced_defaults_are_read_when_validating() -> None:
    def function(first: int, second: str, third: bytes) -> None: ...

    holder = _holder(Callable[[int, str], None])
    with pytest.raises(ValidationError):
        holder(value=function)  # pyright: ignore[reportCallIssue]

    function.__defaults__ = (b"",)
    assert holder(value=function).value is function  # pyright: ignore[reportCallIssue]


def _random_function(generator: random.Random) -> Callable[..., None]:
    # a random signature - positional only, positional and keyword only parameters, some
    # defaulted, with or without *args and **kwargs
    names: Iterator[str] = (f"a{index}" for index in range(100))
    positional_only: list[str] = [next(names) for _ in range(generator.randint(0, 2))]
    positional: list[str] = [next(names) for _ in range(generator.randint(0, 3))]
    keyword_only: list[str] = [next(names) for _ in range(generator.randint(0, 2))]
    defaulted: int = generator.randint(0, len(positional_only) + len(positional))
    parts: list[str] = []
    for index, name in enumerate(positional_only + positional):
        default: str = "=0" if index >= len(positional_only) + len(positional) - defaulted else ""
        parts.append(name + default)
        if index == len(positional_only) - 1:
            parts.append("/")

    if generator.random() < 0.3:
        parts.append("*arguments")

    elif keyword_only:
        parts.append("*")

    parts.extend(name + ("=0" if generator.random() < 0.5 else "") for name in keyword_only)
    if generator.random() < 0.3:
        parts.append("**keywords")

    namespace: dict[str, Any] = {}
    exec(f"def function({', '.join(parts)}): pass", namespace)  # nosec: B102
    return namespace["function"]


def _random_partial(generator: random.Random, function: Callable[..., None]) -> Any:
    names: list[str] = [*inspect.signature(function).parameters, "unknown"]
    keywords: dict[str, Any] = {
        name: 0 for name in names if not name.startswith("*") and generator.random() < 0.25
    }
    arguments: tuple[int, ...] = (0,) * generator.randint(0, 2)
    return partial(function, *arguments, **keywords)


def _calls(value: Any, positional: int, extensible: bool) -> bool:
    # the functions do nothing, so actually calling them is the reference - inspect handles
    # partials and positional only parameters passed by name differently. Arguments which may
    # follow are tried as more positional ones, and as every remaining parameter by name
    function: Any = value
    given: int = 0
    keywords: Mapping[str, Any] = {}
    if isinstance(value, partial):
        function, given, keywords = value.func, len(value.args), value.keywords

    parameters: list[inspect.Parameter] = list(inspect.signature(function).parameters.values())
    for extra in range(8) if extensible else (0,):
        named: dict[str, Any] = {
            parameter.name: 0
            for index, parameter in enumerate(parameters)
            if extensible
            and parameter.name not in keywords
            and (
                parameter.kind is parameter.KEYWORD_ONLY
                or (
                    parameter.kind is parameter.POSITIONAL_OR_KEYWORD
                    and index >= given + positional + extra
                )
            )
        }
        try:
            value(*((None,) * (positional + extra)), **named)

        except TypeError:
            continue

        return True

    return False


def test_functions_are_accepted_exactly_when_their_signature_binds() -> None:
    generator = random.Random(29)
    holders: Mapping[tuple[int, bool], type[Holder[Any]]] = {
        (0, False): _holder(Callable[[], None]),
        (1, False): _holder(Callable[[int], None]),
        (2, False): _holder(Callable[[int, int], None]),
        (3, False): _holder(Callable[[int, int, int], None]),
        (1, True): _holder(Callable[Concatenate[int, ...], None]),
        (2, True): _holder(Callable[Concatenate[int, int, ...], None]),
    }
    for _ in range(3000):
        function: Callable[..., None] = _random_function(generator)
        value: Any = function if generator.random() < 0.5 else _random_partial(generator, function)
        for (positional, extensible), holder in holders.items():
            expected: bool = _calls(value, positional, extensible)
            try:
                holder(value=value)  # pyright: ignore[reportCallIssue]
                accepted = True

            except ValidationError:
                accepted = False

            assert accepted == expected, (
                inspect.signature(function),
                value,
                positional,
                extensible,
            )


class _Unpacking[*Arguments](State):
    function: Callable[[int, *Arguments], None]


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        param(_one, True, id="none unpacked"),
        param(_two, True, id="one unpacked"),
        param(_three, True, id="two unpacked"),
        param(lambda: None, False, id="the one told missing"),
    ],
)
def test_unpacked_arguments_stand_for_any_number_of_them(value: Any, accepted: bool) -> None:
    if accepted:
        assert _Unpacking(function=value).function is value

    else:
        with pytest.raises(ValidationError):
            _Unpacking(function=value)


class _StaticCallee:
    @staticmethod
    def __call__(first: int, second: str) -> None: ...


class _StaticCalleeOfOne:
    @staticmethod
    def __call__(first: int) -> None: ...


class _InheritedCallee(_Callee):
    pass


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        param(_StaticCallee(), True, id="static"),
        param(_StaticCalleeOfOne(), False, id="static, too few"),
        param(_InheritedCallee(), True, id="inherited"),
        param({}.get, True, id="bound builtin"),
        param(str.replace, False, id="method descriptor"),
        param(operator.itemgetter(0), False, id="object of a builtin class, taking one"),
    ],
)
def test_objects_are_called_the_way_their_class_tells(value: Any, accepted: bool) -> None:
    holder = _holder(Callable[[int, str], None])
    for _ in range(2):  # read once, then answered from the cache
        if accepted:
            assert holder(value=value).value is value  # pyright: ignore[reportCallIssue]

        else:
            with pytest.raises(ValidationError):
                holder(value=value)  # pyright: ignore[reportCallIssue]


def test_validation_from_a_mapping_reads_a_snapshot_of_it() -> None:
    given: dict[str, Any] = {}

    def mutating(value: Any) -> Any:
        given["second"] = 2  # a validator changing the mapping being validated
        given["extra"] = True
        return value

    class Snapshotted(State):
        first: Annotated[int, Validator(mutating)]
        second: int = 0

    given.update(first=1)
    snapshotted: Snapshotted = Snapshotted.from_mapping(given)
    # the later field is read from the mapping as it was given, the extra key is unseen
    assert snapshotted.first == 1
    assert snapshotted.second == 0


# A union nested in a value accepted as it is is told about once - checked and validated in one
# walk where no code of the user runs - so such a document takes time growing with its size,
# not with the square of how deep it goes, and is accepted, converted and refused as it always
# was.


def _nested_mapping(depth: int, leaf: Any) -> Any:
    value = leaf
    for _ in range(depth):
        value = {"a": value}
    return value


def _nested_mixed(depth: int, leaf: Any) -> Any:
    value = leaf
    for level in range(depth):
        value = {"a": value} if level % 2 else [value]
    return value


class _Document(State):
    params: Mapping[str, BasicValue]


def _best_time(validating: Callable[[], Any]) -> float:
    best = float("inf")
    for _ in range(5):
        started = perf_counter()
        for _ in range(10):  # long enough a sample for a pause of the runner not to decide it
            validating()
        best = min(best, perf_counter() - started)
    return best


def _validating_document(source: str, depth: int) -> Callable[[], Any]:
    if source == "json":
        text = '{"params":{"x":' + '{"a":' * depth + "1" + "}" * depth + "}}"
        return lambda: _Document.from_json(text)

    value = {"x": _nested_mapping(depth, 1)}
    return lambda: _Document(params=value)


@pytest.mark.skipif(
    "ASAN_OPTIONS" in os.environ,
    reason="the sanitizer runtime does not keep the time per allocation constant",
)
@pytest.mark.parametrize("source", ["value", "json"])
def test_nested_values_validate_in_time_linear_in_their_depth(source: str) -> None:
    shallow = _best_time(_validating_document(source, 2000))
    deep = _best_time(_validating_document(source, 8000))
    # four times as deep - linear takes about four times as long, quadratic sixteen times
    assert deep < shallow * 8


def test_deeply_nested_values_are_validated_into_immutable_shapes() -> None:
    depth = 3000
    value: Any = Holder[BasicValue](value=_nested_mixed(depth, "leaf")).value
    for level in reversed(range(depth)):
        if level % 2:
            assert type(value) is Map
            assert list(value) == ["a"]
            value = value["a"]
        else:
            assert type(value) is tuple
            assert len(value) == 1
            value = value[0]

    assert value == "leaf"


def _assert_same_shape(validated: Any, expected: Any) -> None:
    assert type(validated) is type(expected)
    if isinstance(expected, Map):
        assert list(validated) == list(expected)
        for key, element in expected.items():
            _assert_same_shape(validated[key], element)

    elif isinstance(expected, tuple):
        assert len(validated) == len(expected)
        for given, element in zip(validated, expected, strict=True):
            _assert_same_shape(given, element)

    else:
        assert validated == expected


NESTED_CHOICES: list[tuple[type[Holder[Any]], Any, Any]] = [
    (Holder[Mapping[str, Sequence[int] | Sequence[str]] | None], {"a": ["x"]}, Map({"a": ("x",)})),
    (
        Holder[Mapping[str, Sequence[int] | Sequence[str]] | None],
        {"a": [1.0, 2]},
        Map({"a": (1, 2)}),
    ),
    (
        Holder[Mapping[str, str | float | int] | None],
        {"i": 1, "f": 1.0, "s": "1"},
        Map({"i": 1, "f": 1.0, "s": "1"}),
    ),
    (Holder[Mapping[str, bool | int] | None], {"a": 1.0, "b": True}, Map({"a": 1, "b": True})),
    (
        Holder[Mapping[str, Inner | Mapping[str, int]] | None],
        {"a": {"x": 1}},
        Map({"a": Map({"x": 1})}),
    ),
    # equal unions are one to the generic holder - this one differs from the one above by `int`
    (
        Holder[Mapping[str, Mapping[str, int] | Inner] | int],
        {"a": {"x": 1.0}},
        Map({"a": Map({"x": 1})}),
    ),
    (
        Holder[Mapping[str, Inner | Mapping[str, str]] | None],
        {"a": {"x": 1.0}},
        Map({"a": Inner(x=1)}),
    ),
    (Holder[Mapping[int, BasicValue] | str], {1: {"a": [1]}}, Map({1: Map({"a": (1,)})})),
    (
        Holder[Mapping[int | str, BasicValue] | None],
        {1: [1], "x": {"y": 1.5}},
        Map({1: (1,), "x": Map({"y": 1.5})}),
    ),
    (Holder[Sequence[int] | int], 3.0, 3),
    (Holder[Tree], [1, [2.0, [3]]], (1, (2, (3,)))),
    (
        Holder[BasicValue],
        [{"a": [1, 2.5, "x", None, True]}, []],
        (Map({"a": (1, 2.5, "x", None, True)}), ()),
    ),
]


@pytest.mark.parametrize(("holder", "value", "expected"), NESTED_CHOICES)
def test_nested_unions_choose_the_same_alternative(
    holder: type[Holder[Any]],
    value: Any,
    expected: Any,
) -> None:
    validated = holder(value=value).value
    _assert_same_shape(validated, expected)


@pytest.mark.parametrize(
    "given",
    [
        Map({"x": Map({"y": (1, (2, "z"))})}),
        (1, (2, 3), Map({"a": (4,)})),
    ],
    ids=["map", "tuple"],
)
def test_nested_values_accepted_as_they_are_are_kept(given: Any) -> None:
    assert Holder[BasicValue](value=given).value is given


def test_code_of_the_user_runs_once_for_values_nested_in_unions() -> None:
    validated: list[Any] = []
    verified: list[Any] = []

    def validating(value: Any) -> Any:
        validated.append(value)
        return value

    def verifying(value: int) -> int:
        verified.append(value)
        if value < 0:
            raise ValueError("negative")

        return value

    class Recorded(State):
        a: Annotated[int, Validator(validating), Verifier(verifying)]

    type Recording = Mapping[str, Recording] | Sequence[Recording] | Recorded | str

    holder = Holder[Recording]
    # what validating converts - `2.0` to an int, a mapping to a Recorded - is not a Recording
    given: Any = {"x": [{"q": ["s", {"a": 1}]}, {"a": 2.0}, Recorded(a=3), "z"]}
    validated.clear()
    verified.clear()
    holder(value=given)
    assert validated == [1, 2.0]
    assert verified == [1, 2]

    validated.clear()
    verified.clear()
    given = {"x": [{"a": -1}]}
    with pytest.raises(ValidationError):
        holder(value=given)

    assert validated == [-1]
    assert verified == [-1]


class _Converted:
    seen: list[Any]

    def __init__(self, value: Any) -> None:
        self.value = value

    @classmethod
    def validate(cls, value: Any) -> _Converted:
        cls.seen.append(value)
        return value if isinstance(value, cls) else cls(value)


type _ConvertedTree = Mapping[str, _ConvertedTree] | Sequence[_ConvertedTree] | _Converted | str


def test_classes_of_the_user_validate_once_for_values_nested_in_unions() -> None:
    _Converted.seen = []
    first = _Converted(1)
    given: Any = {"x": {"y": [first, 5, "s", [first]]}}  # `5` is converted to a _Converted
    validated: Any = Holder[_ConvertedTree](value=given).value
    assert _Converted.seen == [first, 5, first]
    assert validated["x"]["y"][0] is first


class _Iterated(Sequence[Any]):
    def __init__(self, items: Sequence[Any], reads: list[str]) -> None:
        self.items = list(items)
        self.reads = reads

    def __getitem__(self, index: Any) -> Any:
        return self.items[index]

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[Any]:
        self.reads.append("iter")
        return iter(self.items)


def test_sequences_of_the_user_are_read_as_often_as_before() -> None:
    # a container of the user is checked by every union it is nested in, then validated -
    # what it runs to be read is never left out, nor run more often
    reads: list[str] = []
    value = {"a": _Iterated([1, _Iterated(["x", {"b": 1}], reads)], reads)}
    validated = Holder[BasicValue](value=value).value
    _assert_same_shape(validated, Map({"a": (1, ("x", Map({"b": 1})))}))
    assert len(reads) == 7


class _Keyed(str):
    calls: list[str]
    hashed_as: int  # the hash of an int does not change with the seed of str hashes

    def __hash__(self) -> int:
        self.calls.append("hash")
        return self.hashed_as

    def __eq__(self, other: object) -> bool:
        self.calls.append("eq")
        return str.__eq__(self, other)


class _Entries(State):
    value: Mapping[str | int, Sequence[int] | Inner] | None


@pytest.mark.parametrize(
    ("hashed_as", "entries", "outcome", "expected"),
    [
        # a value which changes, then one which is checked only, or refused
        param(100, {"k": [1], 2: Inner(x=1)}, {"k": (1,), 2: Inner(x=1)}, ["hash"], id="checked"),
        param(100, {"k": [1], 2: "x"}, ValidationError, ["hash"], id="refused"),
        # a key of the user which an int key whose value changes collides with
        param(
            1,
            {"k": (0,), 1: [1], 2: Inner(x=1)},
            {"k": (0,), 1: (1,), 2: Inner(x=1)},
            ["eq"],
            id="colliding",
        ),
    ],
)
def test_keys_of_the_user_are_hashed_and_compared_as_often_as_before(
    hashed_as: int,
    entries: dict[str | int, Any],
    outcome: dict[str | int, Any] | type[ValidationError],
    expected: list[str],
) -> None:
    # the first pass of the union leaves such a mapping to be validated after it - setting
    # its entries there would hash and compare its keys once more
    calls: list[str] = []
    key = _Keyed("k")
    key.calls = calls
    key.hashed_as = hashed_as
    given = {key if name == "k" else name: element for name, element in entries.items()}
    calls.clear()  # what making the dictionary ran
    if isinstance(outcome, dict):
        validated = _Entries(value=given).value
        assert calls == expected
        assert validated is not None
        assert list(validated.items()) == list(outcome.items())

    else:
        with pytest.raises(outcome):
            _Entries(value=given)

        assert calls == expected


def _failure_path(error: BaseException) -> list[str]:
    # the messages from the outermost failure to the innermost one, through the first
    # failure of each union
    path: list[str] = []
    current: BaseException | None = error
    while current is not None:
        path.append(str(current))
        match current:
            case ValidationError(cause=cause):
                current = cause

            case ExceptionGroup(exceptions=exceptions):
                nested = [
                    exception for exception in exceptions if isinstance(exception, ValidationError)
                ]
                current = nested[0] if nested else None

            case _:
                current = None

    return path


def _alternatives(error: ValidationError) -> Sequence[Exception]:
    # the failures of the alternatives of the union which refused a value
    match error.cause:
        case ExceptionGroup(exceptions=exceptions):
            return exceptions

        case cause:
            raise AssertionError(f"not refused by a union: {cause!r}")


def test_a_value_refused_deep_in_a_document_is_reported_at_its_path() -> None:
    with pytest.raises(ValidationError) as exc:
        _Document(params={"x": {"a": [1, {"b": b"x"}]}})

    refused = (
        "is not matching any of the allowed alternatives:"
        " Mapping | Sequence | str|float|int|bool|None (3 sub-exceptions)"
    )
    assert _failure_path(exc.value) == [
        f"Validation of .params[x] failed: 'dict' {refused}",
        f"'dict' {refused}",
        f"Validation of [a] failed: 'list' {refused}",
        f"'list' {refused}",
        f"Validation of [1] failed: 'dict' {refused}",
        f"'dict' {refused}",
        f"Validation of [b] failed: 'bytes' {refused}",
        f"'bytes' {refused}",
    ]
    innermost = exc.value
    for _ in range(3):
        innermost = next(
            exception
            for exception in _alternatives(innermost)
            if isinstance(exception, ValidationError)
        )

    assert [str(exception) for exception in _alternatives(innermost)] == [
        "'bytes' is not matching expected type of 'Mapping'",
        "'bytes' is not matching expected type of 'Sequence'",
        "'bytes' is not matching any of the allowed alternatives:"
        " str | float | int | bool | None (5 sub-exceptions)",
    ]


@pytest.mark.parametrize(
    "aliases",
    [
        "type A = A",
        "type A = B\ntype B = A",
    ],
)
def test_alias_referring_only_to_aliases_ends_instead_of_spinning(aliases: str) -> None:
    # run apart - a walk spinning forever holds the interpreter it runs in. It ends in a
    # RecursionError, which the union passes on rather than trying the next alternative
    program = (
        f"{aliases}\n"
        "from haiway.attributes.function import Function\n"
        "def checked(value: A | int) -> int:\n"
        "    return value\n"
        "print(Function(checked)(1))\n"
    )
    finished = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert finished.returncode == 1, finished.stderr
    assert "RecursionError" in finished.stderr
