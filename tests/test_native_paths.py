import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from functools import reduce
from pathlib import Path
from typing import Any, Literal, Self, override

import pytest

from haiway import Map, Meta, State, ValidationError
from haiway._native import nstruct
from haiway.attributes.native import Kind

# The paths of the native extension the rest of the suite does not reach - found with
# `make coverage-native`. Allocation failures are left out, they can't be caused here.


class Point(State):
    x: int
    y: int


class Points(State):
    values: Sequence[int]
    points: tuple[Point, ...] = ()


@pytest.mark.parametrize("count", (31, 32, 33, 64, 65, 1000))
def test_json_arrays_past_the_inline_buffer(count: int) -> None:
    # the decoder keeps a short array inline and grows onto the heap past it, more than once
    given = Points(
        values=tuple(range(count)),
        points=tuple(Point(x=i, y=-i) for i in range(count)),
    )
    decoded: Points = Points.from_json(given.to_json())
    assert decoded == given
    assert Point.from_json_array(json.dumps([{"x": i, "y": i} for i in range(count)])) == tuple(
        Point(x=i, y=i) for i in range(count)
    )


@pytest.mark.parametrize(
    "text",
    (
        '[{"x": 1, "y": 2} {"x": 3, "y": 4}]',  # no separator
        '[{"x": 1, "y": 2},',  # unterminated
    ),
)
def test_json_array_malformed(text: str) -> None:
    with pytest.raises(ValueError):
        Point.from_json_array(text)


def test_json_from_bytes_not_utf8() -> None:
    with pytest.raises(ValueError):
        Point.from_json(b'{"x": 1, "y": "\xff"}')


class Holder[Value](State):
    value: Value


# a union over more alternatives than fit the bits of a word - built at runtime
def _either(left: Any, right: Any) -> Any:  # noqa: ANN401 - annotations made at runtime
    return left | right


WIDE: Any = reduce(_either, (Literal[f"value-{i}"] for i in range(70)))  # ty: ignore[invalid-type-form]
Wide: type[Holder[Any]] = Holder[WIDE]


class OpenAlternative(State):
    value: tuple[Point, *tuple[int, ...]] | int | str


@pytest.mark.parametrize(
    ("given", "expected"),
    (
        ((Point(x=1, y=2),), (Point(x=1, y=2),)),
        ([Point(x=1, y=2), 3, 4], (Point(x=1, y=2), 3, 4)),  # accepted as it is
        (({"x": 1, "y": 2}, 3), (Point(x=1, y=2), 3)),  # no alternative accepts it as it is
        (3, 3),  # not a sequence
        ("ab", "ab"),  # text, which is no tuple
    ),
)
def test_open_tuple_among_the_alternatives_of_a_union(given: object, expected: object) -> None:
    assert OpenAlternative(value=given).value == expected  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("given", ((), (Point(x=1, y=2), "x"), [{"x": 1}]))
def test_open_tuple_among_the_alternatives_of_a_union_refused(given: object) -> None:
    with pytest.raises(ValidationError):
        OpenAlternative(value=given)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("index", (0, 63, 64, 69))
def test_union_past_a_word_of_alternatives(index: int) -> None:
    assert Wide(value=f"value-{index}").value == f"value-{index}"


def test_union_past_a_word_of_alternatives_refused() -> None:
    with pytest.raises(ValidationError):
        Wide(value="value-70")


def test_meta_among_the_alternatives_of_a_union_is_kept_as_it_is() -> None:
    meta = Meta.of({"a": 1})
    assert Holder[Meta | int](value=meta).value is meta


@pytest.mark.parametrize(("given", "expected"), (([1, 2], (1, 2)), ("ab", "ab")))
def test_validated_alternative_of_a_union_is_checked_through_what_it_validates(
    given: object,
    expected: object,
) -> None:
    # an iterable is made a snapshot first - the alternative it is is checked as a sequence
    assert Holder[Iterable[int] | str](value=given).value == expected  # ty: ignore[invalid-argument-type]


class _RefusingInts(type):
    @override
    def __instancecheck__(cls, instance: object) -> bool:
        if type(instance) is int:
            raise ValueError("refused")

        return False


class Refusing(metaclass=_RefusingInts):
    pass


def test_union_tries_the_next_alternative_after_one_failing_to_be_checked() -> None:
    # an ordinary failure of checking an alternative refuses it - the next one is tried
    assert Holder[Refusing | int](value=1).value == 1


class Exhausting:
    @classmethod
    def validate(cls, value: object) -> Self:
        raise MemoryError()


class Recursing:
    @classmethod
    def validate(cls, value: object) -> Self:
        raise RecursionError("maximum recursion depth exceeded")


@pytest.mark.parametrize(
    ("alternative", "error"),
    ((Recursing, RecursionError), (Exhausting, MemoryError)),
)
def test_union_passes_on_running_out_of_depth_or_memory(
    alternative: type[Recursing | Exhausting],
    error: type[Exception],
) -> None:
    # an alternative which ran out refused nothing - the next one is not tried
    with pytest.raises(ValidationError) as raised:
        Holder[alternative | str](value=1)  # ty: ignore[invalid-type-form]

    assert type(raised.value.cause) is error


type _Tree = int | Sequence[_Tree]


def test_union_passes_on_a_value_nested_beyond_the_stack() -> None:
    value: Any = 1
    for _ in range(1_000_000):
        value = [value]

    with pytest.raises(ValidationError) as raised:
        Holder[_Tree](value=value)

    assert type(raised.value.cause) is RecursionError


class FailingPathLike:
    def __fspath__(self) -> str:
        raise ValueError("no path")


class Located(State):
    location: Path


def test_path_failing_to_convert() -> None:
    with pytest.raises(ValidationError, match="path format"):
        Located(location=FailingPathLike())  # ty: ignore[invalid-argument-type]


class Counted(State):
    counts: Mapping[str, int]


def test_frozendict_with_nothing_to_convert_becomes_a_map() -> None:
    given: Mapping[str, int] = frozendict.fromkeys(("a",), 1)
    counted = Counted(counts=given)
    assert isinstance(counted.counts, Map)
    assert counted.counts == given


def test_deep_copy_refuses_a_memo_which_is_not_a_dict() -> None:
    with pytest.raises(TypeError, match="memo"):
        Point(x=1, y=2).__deepcopy__([])  # ty: ignore[invalid-argument-type]

    assert deepcopy(Point(x=1, y=2)) == Point(x=1, y=2)


def test_configure_only_once() -> None:
    with pytest.raises(RuntimeError, match="configured already"):
        nstruct.configure(object(), object(), object())


_UNTYPED: Any = nstruct  # the entry points called with what their stubs refuse


@pytest.mark.parametrize(
    "call",
    (
        lambda: nstruct.to_json(object()),  # ty: ignore[invalid-argument-type]
        lambda: nstruct.basic_object(object(), True, ()),  # ty: ignore[invalid-argument-type]
        lambda: nstruct.to_mapping(object(), False),  # ty: ignore[invalid-argument-type]
        lambda: nstruct.from_json(int, "{}", False, False),  # ty: ignore[no-matching-overload]
        lambda: nstruct.compile_plan(int, (), ()),
        lambda: nstruct.validate(object(), 1),  # ty: ignore[invalid-argument-type]
        lambda: nstruct.check(object(), 1),  # ty: ignore[invalid-argument-type]
        lambda: nstruct.compile_spec(()),
        lambda: _UNTYPED.accepts_missing(object()),
        lambda: _UNTYPED.spelled_once(set()),
    ),
)
def test_internal_entry_points_refuse_what_they_are_not_given(call: Callable[[], object]) -> None:
    with pytest.raises(TypeError):
        call()


def test_validating_ignoring_extra_refuses_what_it_is_not_given() -> None:
    not_a_class: Any = int
    missing: tuple[Any, ...] = (Point,)
    with pytest.raises(TypeError, match="Struct class"):
        nstruct.validate_instance(not_a_class, {}, True)

    with pytest.raises(TypeError, match="expects a class, a value and ignore_extra"):
        nstruct.validate_instance(*missing)


def test_validate_instance_leaves_out_keys_which_are_not_attributes_when_told_to() -> None:
    assert nstruct.validate_instance(Point, {"x": 1, "y": 2, "z": 3}, True) == Point(x=1, y=2)
    assert nstruct.validate_instance(Point, {"x": 1, "y": 2}, False) == Point(x=1, y=2)
    with pytest.raises(TypeError, match="Unexpected attribute 'z' for Point"):
        nstruct.validate_instance(Point, {"x": 1, "y": 2, "z": 3}, False)


class ValidatingItself(State):
    @classmethod
    @override
    def validate(cls, value: object, /) -> ValidatingItself:
        return cls()


class InheritingValidation(ValidatingItself):
    pass


@pytest.mark.parametrize(
    ("cls", "expected"),
    [
        (nstruct.Struct, False),
        (State, False),
        (Point, False),
        (ValidatingItself, True),
        (InheritingValidation, True),
    ],
)
def test_validates_itself_tells_a_validate_declared_before_struct(
    cls: type[nstruct.Struct],
    expected: bool,
) -> None:
    assert nstruct.validates_itself(cls) is expected


def test_validates_itself_refuses_what_is_not_a_struct_class() -> None:
    not_a_struct: Any = int
    with pytest.raises(TypeError, match="Struct class"):
        nstruct.validates_itself(not_a_struct)


def test_from_json_refuses_wrong_arguments() -> None:
    missing: tuple[Any, ...] = (Point, "{}", False)
    with pytest.raises(TypeError, match="expects a class, a text, array and ignore_extra"):
        nstruct.from_json(*missing)

    not_a_class: Any = int
    with pytest.raises(TypeError, match="Struct class"):
        nstruct.from_json(not_a_class, "{}", False, False)


class Undecidable:
    def __bool__(self) -> bool:
        raise RuntimeError("undecidable")


@pytest.mark.parametrize("position", [2, 3])
def test_from_json_passes_on_an_error_of_a_flag(position: int) -> None:
    arguments: list[Any] = [Point, '{"x": 1, "y": 2}', False, False]
    arguments[position] = Undecidable()
    with pytest.raises(RuntimeError, match="undecidable"):
        nstruct.from_json(*arguments)


def test_kind_names_every_kind_the_extension_exports() -> None:
    exported: dict[str, int] = {
        name.removeprefix("SPEC_"): getattr(nstruct, name)
        for name in dir(nstruct)
        if name.startswith("SPEC_")
    }

    assert exported == {kind.name: kind.value for kind in Kind}


def test_spelled_once_takes_a_spelling_in_once() -> None:
    spelled: set[Any] = set()
    nstruct.spelled_once(spelled, "a")
    nstruct.spelled_once(spelled, "b")

    with pytest.raises(ValueError, match="same once spelled"):
        nstruct.spelled_once(spelled, "a")

    assert spelled == {"a", "b"}


@pytest.mark.parametrize("container", (frozenset({"a"}), ["a"], {"a": 1}, None))
def test_spelled_once_refuses_what_is_not_a_set(container: object) -> None:
    with pytest.raises(TypeError, match="spelled_once expects a set"):
        _UNTYPED.spelled_once(container, "b")


@pytest.mark.parametrize(
    ("key", "expected"),
    ((None, "null"), (True, "true"), (7, "7"), (float("-inf"), "-inf"), ("a", None), (b"a", None)),
    ids=repr,
)
def test_key_spelling_covers_the_keys_without_a_text_of_their_own(
    key: object,
    expected: str | None,
) -> None:
    assert nstruct.key_spelling(key) == expected


# the first pass of a union validates what it accepts as it is in the same walk - a
# frozendict or a Map is read as it is, and an entry checked only is validated after it
class Entries(State):
    value: Mapping[str, Sequence[int] | Point] | None


@pytest.mark.parametrize(
    ("given", "expected"),
    (
        (Map({"a": [1, 2]}), Map({"a": (1, 2)})),  # a Map whose value changes
        (frozendict({"a": [1]}), Map({"a": (1,)})),  # a frozendict whose value changes
        (frozendict({"a": (1,)}), Map({"a": (1,)})),  # a frozendict with nothing to change
        # a frozendict converted, which no alternative accepts as it is
        (frozendict({"a": [1.0], "b": (2,)}), Map({"a": (1,), "b": (2,)})),
        # an entry which is checked only, then the ones after it
        ({"a": Point(x=1, y=2), "b": [3]}, Map({"a": Point(x=1, y=2), "b": (3,)})),
    ),
)
def test_mapping_accepted_as_it_is_in_a_union(
    given: object, expected: Mapping[str, object]
) -> None:
    validated = Entries(value=given).value  # ty: ignore[invalid-argument-type]
    assert type(validated) is Map
    assert validated == expected
    assert type(validated["a"]) is type(expected["a"])


class ConvertedKeys(State):
    value: Mapping[tuple[Mapping[str, int]], int] | None


def test_mapping_accepted_as_it_is_with_a_key_which_changes() -> None:
    # the key a frozendict is in becomes the one a Map is in - which validating tells
    validated = ConvertedKeys(value={(frozendict({"a": 1}),): 1}).value
    assert validated is not None
    assert validated == {(Map({"a": 1}),): 1}
    ((key,),) = validated
    assert type(key) is Map


# the first pass of a union makes the elements while each is, and checks the rest only from
# the first which is checked only - through the spec of every element, or of each position
@pytest.mark.parametrize(
    ("annotation", "given", "expected"),
    (
        (Sequence[int | Point] | None, [1, Point(x=1, y=2), 2], (1, Point(x=1, y=2), 2)),
        (tuple[int, Point, int] | None, [1, Point(x=1, y=2), 2], (1, Point(x=1, y=2), 2)),
        (
            tuple[int, *tuple[Point | int, ...]] | None,
            [1, Point(x=1, y=2), 2],
            (1, Point(x=1, y=2), 2),
        ),
        (
            Mapping[str, int | Point] | None,
            {"a": 1, "b": Point(x=1, y=2), "c": 2},
            Map({"a": 1, "b": Point(x=1, y=2), "c": 2}),
        ),
    ),
)
def test_union_checks_the_rest_after_an_element_checked_only(
    annotation: object,
    given: object,
    expected: object,
) -> None:
    assert Holder[annotation](value=given).value == expected  # ty: ignore[invalid-type-form]


@pytest.mark.parametrize(
    ("annotation", "given"),
    (
        (Sequence[int | Point] | None, [1, Point(x=1, y=2), "x"]),
        (tuple[int, Point, int] | None, [1, Point(x=1, y=2), "x"]),
        (Mapping[str, int | Point] | None, {"a": 1, "b": Point(x=1, y=2), "c": "x"}),
        (Mapping[str, int | Point] | None, {"a": 1, "b": Point(x=1, y=2), 3: 2}),
    ),
)
def test_union_checks_the_rest_after_an_element_checked_only_refused(
    annotation: object,
    given: object,
) -> None:
    with pytest.raises(ValidationError):
        Holder[annotation](value=given)  # ty: ignore[invalid-type-form]


@pytest.mark.parametrize(
    ("annotation", "given", "accepted"),
    (
        (tuple[int, str], (1, "a"), True),
        (tuple[int, str], (1, 2), False),
        (tuple[int, *tuple[str, ...]], (1, "a", "b"), True),
        (tuple[int, *tuple[str, ...]], (1, "a", 2), False),
        (Mapping[str, int], {"a": 1}, True),
        (Mapping[str, int], {"a": "b"}, False),
        (Mapping[str, int], {1: 1}, False),
    ),
)
def test_variant_checks_the_values_of_an_instance_of_the_generic_class(
    annotation: object,
    given: object,
    accepted: bool,
) -> None:
    # an instance of the generic class itself is an instance of a variant whose arguments
    # its values are accepted by as they are - which checks them only, from the first one
    assert isinstance(Holder(value=given), Holder[annotation]) is accepted  # ty: ignore[invalid-type-form]
