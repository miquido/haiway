import threading
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Literal, TypedDict, override

import pytest
from pytest import raises

from haiway import (
    Alias,
    AttributePath,
    Map,
    Missing,
    State,
    ValidationError,
    Verifier,
)
from haiway.attributes import annotations
from haiway.attributes import path as path_module


class SequenceState(State):
    value: int


class DictState(State):
    key: str


class NestedState(State):
    value: float


class RecursiveState(State):
    more: RecursiveState | None


class ExampleState(State):
    answer: str
    nested: NestedState
    recursive: RecursiveState
    list_models: Sequence[SequenceState]
    tuple_models: tuple[SequenceState, ...]
    tuple_mixed_models: tuple[SequenceState, DictState, NestedState]
    dict_models: Mapping[str, DictState]


class OptionalContainerState(State):
    maybe_list: Sequence[SequenceState] | None
    maybe_dict: Mapping[str, DictState] | None


class AnnotatedContainerState(State):
    annotated_answer: Annotated[str, "answer"]
    annotated_list: Annotated[Sequence[SequenceState], "list"]
    annotated_dict: Annotated[Mapping[str, DictState], "dict"]


state: ExampleState = ExampleState(
    answer="testing",
    nested=NestedState(
        value=3.14,
    ),
    recursive=RecursiveState(
        more=RecursiveState(
            more=None,
        ),
    ),
    list_models=[
        SequenceState(value=65),
        SequenceState(value=66),
    ],
    tuple_models=(
        SequenceState(value=42),
        SequenceState(value=21),
    ),
    tuple_mixed_models=(
        SequenceState(value=42),
        DictState(key="C"),
        NestedState(value=3.33),
    ),
    dict_models={
        "A": DictState(key="A"),
        "B": DictState(key="B"),
    },
)

optional_container_state: OptionalContainerState = OptionalContainerState(
    maybe_list=[
        SequenceState(value=1),
        SequenceState(value=2),
    ],
    maybe_dict={
        "A": DictState(key="A"),
    },
)

annotated_container_state: AnnotatedContainerState = AnnotatedContainerState(
    annotated_answer="annotated",
    annotated_list=[
        SequenceState(value=7),
    ],
    annotated_dict={
        "B": DictState(key="B"),
    },
)


def test_id_path_points_to_self() -> None:
    path: AttributePath[ExampleState, ExampleState] = ExampleState._  # ty: ignore[invalid-assignment]
    assert path(state) == state
    assert path.__repr__() == "ExampleState"
    assert str(path) == ""


def test_attribute_path_points_to_attribute() -> None:
    path: AttributePath[ExampleState, str] = ExampleState._.answer  # ty: ignore[invalid-assignment]
    assert path(state) == state.answer
    assert path.__repr__() == "ExampleState.answer"
    assert str(path) == "answer"


def test_nested_attribute_path_points_to_nested_attribute() -> None:
    path: AttributePath[ExampleState, float] = ExampleState._.nested.value  # ty: ignore[invalid-assignment]
    assert path(state) == state.nested.value
    assert path.__repr__() == "ExampleState.nested.value"
    assert str(path) == "nested.value"


def test_recursive_attribute_path_points_to_attribute() -> None:
    path: AttributePath[ExampleState, RecursiveState] = ExampleState._.recursive  # ty: ignore[invalid-assignment]
    assert path(state) == state.recursive
    assert path.__repr__() == "ExampleState.recursive"
    assert str(path) == "recursive"


def test_list_item_path_points_to_item() -> None:
    path: AttributePath[ExampleState, SequenceState] = ExampleState._.list_models[1]  # ty: ignore[invalid-assignment]
    assert path(state) == state.list_models[1]
    assert path.__repr__() == "ExampleState.list_models[1]"
    assert str(path) == "list_models[1]"


def test_tuple_item_path_points_to_item() -> None:
    path: AttributePath[ExampleState, SequenceState] = ExampleState._.tuple_models[1]  # ty: ignore[invalid-assignment]
    assert path(state) == state.tuple_models[1]
    assert path.__repr__() == "ExampleState.tuple_models[1]"
    assert str(path) == "tuple_models[1]"


def test_mixed_tuple_item_path_points_to_item() -> None:
    path: AttributePath[ExampleState, DictState] = ExampleState._.tuple_mixed_models[1]  # ty: ignore[invalid-assignment]
    assert path(state) == state.tuple_mixed_models[1]
    assert path.__repr__() == "ExampleState.tuple_mixed_models[1]"
    assert str(path) == "tuple_mixed_models[1]"


def test_dict_item_path_points_to_item() -> None:
    path: AttributePath[ExampleState, DictState] = ExampleState._.dict_models["B"]  # ty: ignore[invalid-assignment]
    assert path(state) == state.dict_models["B"]
    assert path.__repr__() == "ExampleState.dict_models[B]"
    assert str(path) == "dict_models[B]"


def test_optional_sequence_item_path_points_to_item() -> None:
    path: AttributePath[OptionalContainerState, SequenceState] = (  # ty: ignore[invalid-assignment]
        OptionalContainerState._.maybe_list[1]  # ty: ignore[not-subscriptable]
    )
    assert path(optional_container_state) == optional_container_state.maybe_list[1]  # ty: ignore[not-subscriptable]
    assert path.__repr__() == "OptionalContainerState.maybe_list[1]"
    assert str(path) == "maybe_list[1]"


def test_optional_sequence_item_path_points_to_nested_attribute() -> None:
    path: AttributePath[OptionalContainerState, int] = OptionalContainerState._.maybe_list[0].value  # ty: ignore[invalid-assignment, not-subscriptable]
    assert path(optional_container_state) == optional_container_state.maybe_list[0].value  # ty: ignore[not-subscriptable]
    assert path.__repr__() == "OptionalContainerState.maybe_list[0].value"
    assert str(path) == "maybe_list[0].value"


def test_optional_mapping_item_path_points_to_item() -> None:
    path: AttributePath[OptionalContainerState, DictState] = OptionalContainerState._.maybe_dict[  # ty: ignore[invalid-assignment, not-subscriptable]
        "A"
    ]
    assert path(optional_container_state) == optional_container_state.maybe_dict["A"]  # ty: ignore[not-subscriptable]
    assert path.__repr__() == "OptionalContainerState.maybe_dict[A]"
    assert str(path) == "maybe_dict[A]"


def test_annotated_attribute_path_points_to_attribute() -> None:
    path: AttributePath[AnnotatedContainerState, str] = AnnotatedContainerState._.annotated_answer  # ty: ignore[invalid-assignment]
    assert path(annotated_container_state) == annotated_container_state.annotated_answer
    assert path.__repr__() == "AnnotatedContainerState.annotated_answer"
    assert str(path) == "annotated_answer"


def test_annotated_sequence_item_path_points_to_item() -> None:
    path: AttributePath[AnnotatedContainerState, SequenceState] = (
        AnnotatedContainerState._.annotated_list[0]
    )  # ty: ignore[invalid-assignment]
    assert path(annotated_container_state) == annotated_container_state.annotated_list[0]
    assert path.__repr__() == "AnnotatedContainerState.annotated_list[0]"
    assert str(path) == "annotated_list[0]"


def test_annotated_mapping_item_path_points_to_item() -> None:
    path: AttributePath[AnnotatedContainerState, DictState] = (
        AnnotatedContainerState._.annotated_dict["B"]
    )  # ty: ignore[invalid-assignment]
    assert path(annotated_container_state) == annotated_container_state.annotated_dict["B"]
    assert path.__repr__() == "AnnotatedContainerState.annotated_dict[B]"
    assert str(path) == "annotated_dict[B]"


def test_id_path_set_updates_self() -> None:
    path: AttributePath[ExampleState, ExampleState] = ExampleState._  # ty: ignore[invalid-assignment]
    assert path(state, updated=state) == state
    assert path.__repr__() == "ExampleState"
    assert str(path) == ""


class TwoAttributeState(State):
    text: str
    number: int


two_attribute_state: TwoAttributeState = TwoAttributeState(
    text="text",
    number=7,
)


class QuotedRecursiveState(State):
    value: int = 0
    child: QuotedRecursiveState | None = None


quoted_recursive_state: QuotedRecursiveState = QuotedRecursiveState(
    value=1,
    child=QuotedRecursiveState(value=2),
)


class MutableContainerState(State):
    items: list[int]
    labels: set[str]
    mapping: dict[str, int]


mutable_container_state: MutableContainerState = MutableContainerState(
    items=[1, 2, 3],
    labels={"a"},
    mapping={"key": 1},
)


def test_attribute_path_updates_attribute() -> None:
    path: AttributePath[TwoAttributeState, str] = TwoAttributeState._.text  # ty: ignore[invalid-assignment]
    assert path(two_attribute_state, updated="replaced") == TwoAttributeState(
        text="replaced",
        number=7,
    )


def test_quoted_recursive_attribute_path_points_to_attribute() -> None:
    path: AttributePath[QuotedRecursiveState, QuotedRecursiveState | None] = (
        QuotedRecursiveState._.child
    )  # ty: ignore[invalid-assignment]
    assert path(quoted_recursive_state) == QuotedRecursiveState(value=2)
    assert path.__repr__() == "QuotedRecursiveState.child"


def test_quoted_recursive_nested_attribute_path_points_to_attribute() -> None:
    path: AttributePath[QuotedRecursiveState, int] = QuotedRecursiveState._.child.value  # ty: ignore[invalid-assignment, missing-union-attribute]
    assert path(quoted_recursive_state) == 2
    assert str(path) == "child.value"


def test_mutable_sequence_attribute_path_points_to_coerced_value() -> None:
    path: AttributePath[MutableContainerState, Sequence[int]] = MutableContainerState._.items  # ty: ignore[invalid-assignment]
    assert path(mutable_container_state) == (1, 2, 3)


def test_mutable_sequence_item_path_points_to_item() -> None:
    path: AttributePath[MutableContainerState, int] = MutableContainerState._.items[1]  # ty: ignore[invalid-assignment]
    assert path(mutable_container_state) == 2
    assert path(mutable_container_state, updated=9) == MutableContainerState(
        items=[1, 9, 3],
        labels={"a"},
        mapping={"key": 1},
    )


def test_mutable_set_attribute_path_points_to_coerced_value() -> None:
    path: AttributePath[MutableContainerState, Set[str]] = MutableContainerState._.labels  # ty: ignore[invalid-assignment]
    assert path(mutable_container_state) == frozenset(("a",))


def test_mutable_mapping_item_path_points_to_item() -> None:
    path: AttributePath[MutableContainerState, int] = MutableContainerState._.mapping["key"]  # ty: ignore[invalid-assignment]
    assert path(mutable_container_state) == 1


def test_missing_attribute_path_raises() -> None:
    with raises(AttributeError):
        _ = MutableContainerState._.missing  # ty: ignore[missing-attribute]


class _SerializedLeaf(State):
    field: Annotated[str, Alias("f")]
    plain: int = 0


class _SerializedTyped(TypedDict):
    value: int


type _SerializedLeaves = Sequence[_SerializedLeaf]


class _SerializedRoot(State):
    leaf: Annotated[_SerializedLeaf, Alias("l")]
    optional: _SerializedLeaf | None = None
    items: Annotated[Sequence[_SerializedLeaf], Alias("its")] = ()
    pair: tuple[_SerializedLeaf, ...] = ()
    mapping: Mapping[str, _SerializedLeaf] = Map()
    typed: _SerializedTyped | None = None
    aliased: _SerializedLeaves = ()


@pytest.mark.parametrize(
    ("path", "expected"),
    (
        (_SerializedRoot._.leaf, ("l",)),
        (_SerializedRoot._.leaf.field, ("l", "f")),
        (_SerializedRoot._.leaf.plain, ("l", "plain")),
        (_SerializedRoot._.optional.field, ("optional", "f")),  # ty: ignore[missing-union-attribute]
        (_SerializedRoot._.items[0].field, ("its", 0, "f")),
        (_SerializedRoot._.pair[2].field, ("pair", 2, "f")),
        (_SerializedRoot._.mapping["key"].field, ("mapping", "key", "f")),
        (_SerializedRoot._.typed["value"], ("typed", "value")),  # ty: ignore[not-subscriptable]
        (_SerializedRoot._.aliased[1].field, ("aliased", 1, "f")),
    ),
    ids=(
        "alias",
        "nested-alias",
        "no-alias",
        "optional",
        "sequence-index",
        "tuple-index",
        "mapping-key",
        "typed-dict",
        "type-alias",
    ),
)
def test_serialized_components_resolve_aliases(
    path: AttributePath[Any, Any],
    expected: tuple[str | int, ...],
) -> None:
    assert path.serialized_components == expected


def test_serialized_components_keep_python_components_untouched() -> None:
    path = _SerializedRoot._.items[0].field
    assert path.components == ("items", "[0]", "field")  # ty: ignore[missing-attribute]
    assert str(path) == "items[0].field"
    assert path.serialized_components == ("its", 0, "f")  # ty: ignore[missing-attribute]


class _SerializedFixedTuple(State):
    pair: tuple[_SerializedLeaf, _SerializedLeaf]
    by_int: Mapping[int, _SerializedLeaf] = Map()


def _resolved_in_mapping(
    mapping: Any,  # noqa: ANN401 - walked by keys and indexes
    components: Sequence[str | int],
) -> Any:  # noqa: ANN401 - whatever the components lead to
    for component in components:
        mapping = mapping[component]

    return mapping


def test_serialized_components_locate_values_in_to_mapping() -> None:
    value = _SerializedRoot(
        leaf=_SerializedLeaf(field="a", plain=1),
        optional=_SerializedLeaf(field="b"),
        items=(_SerializedLeaf(field="c"), _SerializedLeaf(field="d", plain=7)),
        pair=(_SerializedLeaf(field="e"),),
        mapping={"key": _SerializedLeaf(field="g")},
        typed={"value": 5},
        aliased=(_SerializedLeaf(field="h"), _SerializedLeaf(field="i")),
    )
    mapping = value.to_mapping()

    for path in (
        _SerializedRoot._.leaf.field,
        _SerializedRoot._.leaf.plain,
        _SerializedRoot._.optional.field,  # ty: ignore[missing-union-attribute]
        _SerializedRoot._.items[1].field,
        _SerializedRoot._.items[1].plain,
        _SerializedRoot._.pair[0].field,
        _SerializedRoot._.mapping["key"].field,
        _SerializedRoot._.aliased[1].field,
    ):
        assert _resolved_in_mapping(mapping, path.serialized_components) == path(value), (  # ty: ignore[missing-attribute, not-callable]
            f"{path!r} not found under {path.serialized_components}"  # ty: ignore[missing-attribute]
        )

    # a TypedDict is read by its keys, as a mapping is
    typed: Any = _SerializedRoot._.typed["value"]  # ty: ignore[not-subscriptable]
    assert _resolved_in_mapping(mapping, typed.serialized_components) == typed(value) == 5


def test_serialized_components_use_alias_not_python_name() -> None:
    mapping = _SerializedRoot(leaf=_SerializedLeaf(field="a")).to_mapping()
    assert "l" in mapping
    assert "leaf" not in mapping
    assert "leaf" not in _SerializedRoot._.leaf.serialized_components  # ty: ignore[missing-attribute]


def test_serialized_components_of_fixed_tuple_element() -> None:
    path = _SerializedFixedTuple._.pair[1].field
    assert path.serialized_components == ("pair", 1, "f")  # ty: ignore[missing-attribute]


def test_serialized_components_stringify_mapping_keys() -> None:
    path = _SerializedFixedTuple._.by_int[3].field
    assert path.serialized_components == ("by_int", "3", "f")  # ty: ignore[missing-attribute]


def test_serialized_components_are_stable_across_repeated_access() -> None:
    first = _SerializedRoot._.items[0].field
    second = _SerializedRoot._.items[0].field
    assert first is second
    assert first.serialized_components == second.serialized_components  # ty: ignore[missing-attribute]
    # a different index of the same path does not leak into the cached one
    assert _SerializedRoot._.items[5].field.serialized_components == ("its", 5, "f")  # ty: ignore[missing-attribute]
    assert first.serialized_components == ("its", 0, "f")  # ty: ignore[missing-attribute]


def test_serialized_components_of_root_path_are_empty() -> None:
    assert _SerializedRoot._.serialized_components == ()  # ty: ignore[missing-attribute]


def test_serialized_components_return_immutable_sequence() -> None:
    assert isinstance(_SerializedRoot._.leaf.serialized_components, tuple)  # ty: ignore[missing-attribute]


def test_serialized_components_align_with_components() -> None:
    path = _SerializedRoot._.items[0].field
    assert len(path.serialized_components) == len(path.components)  # ty: ignore[missing-attribute]


# the first use of a path from several threads at once gives every one of them the same path

_THREADS = 16
_ROUNDS = 100


def _paths_found_by_threads(
    root: object,
    path_of: Callable[[Any], Any],
) -> set[int]:
    barrier: threading.Barrier = threading.Barrier(_THREADS, timeout=10)
    found: list[Any] = [None] * _THREADS
    failures: list[BaseException] = []

    def work(index: int) -> None:
        try:
            barrier.wait()
            found[index] = path_of(root)

        except BaseException as exc:
            failures.append(exc)

    threads: list[threading.Thread] = [
        threading.Thread(target=work, args=(index,)) for index in range(_THREADS)
    ]
    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert not failures, failures
    assert all(isinstance(path, AttributePath) for path in found), found
    return {id(path) for path in found}


def _same_path_for_all_threads(
    make_root: Callable[[], Any],
    path_of: Callable[[Any], Any],
) -> bool:
    # paths are kept on the class, so each round starts with the first use of a new one
    return all(len(_paths_found_by_threads(make_root(), path_of)) == 1 for _ in range(_ROUNDS))


def _new_state_class() -> Any:  # noqa: ANN401 - a class made at runtime
    class Created(State):
        value: int
        items: Sequence[int] = ()

    return Created


def test_first_use_of_an_attribute_path_from_threads_gives_one_path() -> None:
    assert _same_path_for_all_threads(_new_state_class, lambda root: root._.value)


def test_first_use_of_an_item_path_from_threads_gives_one_path() -> None:
    assert _same_path_for_all_threads(_new_state_class, lambda root: root._.items[0])


def test_item_paths_kept_are_still_bounded() -> None:
    root: Any = _new_state_class()
    paths: Any = root._.items
    for index in range(1000):
        _ = paths[index]

    assert len(paths.__children__) <= 256


class _Shaped(State):
    literal: Literal["a", "b"] = "a"
    anything: Any = None
    optional: int | Missing = Missing
    real: float = 0.0
    flag: bool = False


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("literal", "b", id="literal"),
        pytest.param("anything", [1], id="any"),
        pytest.param("optional", 1, id="missing union"),
    ],
)
def test_paths_read_and_update_attributes_of_any_annotation(name: str, value: object) -> None:
    path: AttributePath[_Shaped, Any] = getattr(_Shaped._, name)
    initial = _Shaped()
    assert path(initial) is getattr(initial, name)

    updated: _Shaped = path(initial, value)
    assert path(updated) == getattr(_Shaped(**{name: value}), name)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("real", 1, id="int as float"),
        pytest.param("flag", "true", id="str as bool"),
        pytest.param("literal", "b", id="literal"),
    ],
)
def test_path_updates_validate_as_construction_does(name: str, value: object) -> None:
    path: AttributePath[_Shaped, Any] = getattr(_Shaped._, name)
    expected: Any = getattr(_Shaped(**{name: value}), name)  # ty: ignore[invalid-argument-type]
    updated: Any = getattr(path(_Shaped(), value), name)
    assert updated == expected
    assert type(updated) is type(expected)


def test_path_updates_refuse_what_construction_refuses() -> None:
    with raises(ValidationError) as constructed:
        _Shaped(**{"literal": "c"})  # ty: ignore[invalid-argument-type]

    with raises(ValidationError) as updated:
        _Shaped._.literal(_Shaped(), "c")  # ty: ignore[not-callable]

    assert updated.value.path == constructed.value.path


def _refusing_five(value: int) -> int:
    if value == 5:
        raise ValueError("five refused")

    return value


class _Inner(State):
    number: Annotated[int, Verifier(_refusing_five)] = 0
    items: Sequence[int] = ()


class _Outer(State):
    inner: _Inner = _Inner()
    many: Sequence[_Inner] = ()
    named: Mapping[str, _Inner] = Map()


@pytest.mark.parametrize(
    ("update", "construct"),
    [
        pytest.param(
            lambda outer: _Outer._.inner.items(outer, [1, "x"]),  # ty: ignore[not-callable]
            lambda: _Outer(inner={"items": [1, "x"]}),  # ty: ignore[invalid-argument-type]
            id="attribute",
        ),
        pytest.param(
            lambda outer: _Outer._.inner.number(outer, 5),  # ty: ignore[not-callable]
            lambda: _Outer(inner={"number": 5}),  # ty: ignore[invalid-argument-type]
            id="verified",
        ),
        pytest.param(
            lambda outer: _Outer._.many[0].number(outer, 5),  # ty: ignore[not-callable]
            lambda: _Outer(many=[{"number": 5}]),  # ty: ignore[invalid-argument-type]
            id="sequence item",
        ),
        pytest.param(
            lambda outer: _Outer._.named["a"].number(outer, 5),  # ty: ignore[not-callable]
            lambda: _Outer(named={"a": {"number": 5}}),  # ty: ignore[invalid-argument-type]
            id="mapping item",
        ),
    ],
)
def test_path_update_failures_report_the_whole_path(
    update: Callable[[_Outer], _Outer],
    construct: Callable[[], _Outer],
) -> None:
    outer = _Outer(many=[_Inner()], named={"a": _Inner()})
    with raises(ValidationError) as constructed:
        construct()

    with raises(ValidationError) as updated:
        update(outer)

    assert tuple(updated.value.path) == tuple(constructed.value.path)
    assert type(updated.value.cause) is type(constructed.value.cause)


@dataclass(frozen=True)
class _Plain:
    number: int = 0


class _HoldingPlain(State):
    plain: _Plain = _Plain()


def test_path_updates_of_other_objects_take_values_as_they_do() -> None:
    # a dataclass validates nothing - a path updating it neither, as on construction
    holding = _HoldingPlain()
    updated = _HoldingPlain._.plain.number(holding, "text")  # ty: ignore[not-callable]
    assert updated.plain == _Plain(number="text")  # ty: ignore[invalid-argument-type]


def test_path_of_the_root_replaces_it_with_a_root() -> None:
    replacement = _Shaped()
    assert _Shaped._(_Shaped(), replacement) is replacement  # ty: ignore[not-callable]


def test_path_of_the_root_refuses_what_is_not_a_root() -> None:
    with raises(TypeError, match="unexpected value of 'str'"):
        _Shaped._(_Shaped(), "bad")  # ty: ignore[not-callable]


# paths walk the attribute tree the class resolved

type _Optional[T] = T | None


class _Item(State):
    name: str = "item"


class _Box[T](State):
    many: Sequence[T] = ()


class _ItemDict(TypedDict):
    inner: _Item


@dataclass(frozen=True)
class _HoldingItem:
    inner: _Item


class _Tree(State):
    box: _Box[_Item] = _Box[_Item]()
    optional: _Optional[_Item] = None
    present: _Item | Missing | None = Missing
    either: _Item | _Box[_Item] = _Item()
    open_tuple: tuple[int, *tuple[_Item, ...]] = (0,)
    closed: tuple[int, *tuple[_Item, ...], str] = (0, "end")
    typed: _ItemDict | None = None
    tags: Set[str] = frozenset()
    holding: _HoldingItem | None = None


_tree: _Tree = _Tree(
    box=_Box[_Item](many=(_Item(name="boxed"),)),
    optional=_Item(name="optional"),
    present=_Item(name="present"),
    open_tuple=(0, _Item(name="first"), _Item(name="second")),
    typed={"inner": _Item(name="typed")},
    tags={"tag"},
    holding=_HoldingItem(inner=_Item(name="held")),
)


def test_path_reaches_items_of_a_bound_type_parameter() -> None:
    path = _Tree._.box.many[0].name
    assert path(_tree) == "boxed"  # ty: ignore[not-callable]
    assert path(_tree, "updated").box.many[0].name == "updated"  # ty: ignore[not-callable]


def test_path_continues_through_an_optional_alias() -> None:
    assert _Tree._.optional.name(_tree) == "optional"  # ty: ignore[missing-union-attribute, not-callable]


def test_path_continues_through_an_optional_with_missing() -> None:
    assert _Tree._.present.name(_tree) == "present"  # ty: ignore[missing-union-attribute, not-callable]


def test_path_refuses_a_union_of_several_types_when_built() -> None:
    # an attribute which can't be reached is an AttributeError, as `hasattr` expects -
    # an item which can't be reached is a TypeError
    with raises(AttributeError, match="either"):
        _ = _Tree._.either.name  # ty: ignore[missing-union-attribute]

    assert not hasattr(_Tree._.either, "name")
    with raises(TypeError, match="either"):
        _ = _Tree._.either[0]  # ty: ignore[not-subscriptable]


def test_path_reaches_variadic_elements_of_an_open_tuple() -> None:
    assert _Tree._.open_tuple[1].name(_tree) == "first"  # ty: ignore[not-callable]
    assert _Tree._.open_tuple[0](_tree) == 0  # ty: ignore[not-callable]
    updated: _Tree = _Tree._.open_tuple[2].name(_tree, "changed")  # ty: ignore[not-callable, unsound-assignment]
    assert updated.open_tuple[2] == _Item(name="changed")


def test_path_refuses_ambiguous_positions_of_an_open_tuple() -> None:
    assert _Tree._.closed[0](_tree) == 0  # ty: ignore[not-callable]
    assert _Tree._.closed[-1](_tree) == "end"  # ty: ignore[not-callable]
    with raises(TypeError, match="closed"):
        _ = _Tree._.closed[1]

    with raises(TypeError, match="closed"):
        _ = _Tree._.closed[-2]

    # the last element is the leading one of a tuple holding nothing else
    with raises(TypeError, match="open_tuple"):
        _ = _Tree._.open_tuple[-1]


def test_path_reaches_typed_dict_keys_as_items() -> None:
    path = _Tree._.typed["inner"].name  # ty: ignore[not-subscriptable]
    assert path(_tree) == "typed"  # ty: ignore[not-callable]
    assert path.serialized_components == ("typed", "inner", "name")  # ty: ignore[missing-union-attribute]
    updated: _Tree = path(_tree, "changed")  # ty: ignore[not-callable, unsound-assignment]
    assert updated.typed == {"inner": _Item(name="changed")}


def test_path_refuses_typed_dict_keys_as_attributes() -> None:
    with raises(AttributeError, match=r"reached as items, \['inner'\]"):
        _ = _Tree._.typed.inner  # ty: ignore[missing-attribute]

    with raises(TypeError, match="missing"):
        _ = _Tree._.typed["missing"]  # ty: ignore[not-subscriptable, invalid-typed-dict-key]


def test_path_refuses_items_of_a_set_naming_the_attribute() -> None:
    with raises(TypeError, match="tags"):
        _ = _Tree._.tags[0]  # ty: ignore[not-subscriptable]


def test_path_reaches_attributes_of_other_objects_through_their_hints() -> None:
    path = _Tree._.holding.inner.name  # ty: ignore[missing-union-attribute]
    assert path(_tree) == "held"  # ty: ignore[not-callable]
    assert path(_tree, "changed").holding == _HoldingItem(inner=_Item(name="changed"))  # ty: ignore[not-callable]


def test_path_refuses_private_attributes_when_built() -> None:
    with raises(AttributeError, match="forbidden"):
        _ = _Tree._._private  # ty: ignore[missing-attribute]  # noqa: SLF001


# subjects of another type are refused whether or not assertions run - this module is also
# run with `python -O`


def test_path_refuses_a_root_of_another_type() -> None:
    with raises(TypeError, match="unexpected root of '_Item'"):
        _Tree._.optional(_Item())  # ty: ignore[not-callable]

    with raises(TypeError, match="unexpected root of '_Item'"):
        _Tree._.optional(_Item(), None)  # ty: ignore[not-callable]


def test_path_refuses_a_subject_of_another_type_along_the_way() -> None:
    misplaced: _Tree = _Tree(holding=_HoldingItem(inner="text"))  # ty: ignore[invalid-argument-type]
    with raises(TypeError, match="unexpected subject of 'str' instead of '_Item'"):
        _Tree._.holding.inner.name(misplaced)  # ty: ignore[missing-union-attribute, not-callable]

    with raises(TypeError, match="unexpected subject of 'str' instead of '_Item'"):
        _Tree._.holding.inner.name(misplaced, "changed")  # ty: ignore[missing-union-attribute, not-callable]


def test_path_lets_a_missing_attribute_raise_its_own_error() -> None:
    incomplete: _HoldingItem = object.__new__(_HoldingItem)
    holding: _Tree = _Tree(holding=incomplete)
    with raises(AttributeError, match="inner"):
        _Tree._.holding.inner(holding)  # ty: ignore[missing-union-attribute, not-callable]


def _resolved_alias() -> annotations.AliasAttribute:
    alias = annotations.AliasAttribute(type_alias="Alias", module=__name__)
    alias.resolve(annotations.IntegerAttribute())
    return alias


class _Color(StrEnum):
    RED = "red"


class _Size(IntEnum):
    SMALL = 1


_EVERY_ATTRIBUTE: Sequence[Any] = (
    _resolved_alias(),
    annotations.AnyAttribute(),
    annotations.BoolAttribute(),
    annotations.BytesAttribute(),
    annotations.CustomAttribute(base=_HoldingItem),
    annotations.DateAttribute(),
    annotations.DatetimeAttribute(),
    annotations.FloatAttribute(),
    annotations.FunctionAttribute(base=Callable[[], None]),
    annotations.IntEnumAttribute(base=_Size),
    annotations.IntegerAttribute(),
    annotations.LiteralAttribute(base=Literal["a"], values=("a",)),
    annotations.MappingAttribute(
        base=Mapping[str, int],
        keys=annotations.StringAttribute(),
        values=annotations.IntegerAttribute(),
    ),
    annotations.MetaAttribute(),
    annotations.MissingAttribute(),
    annotations.NoneAttribute(),
    _Item.__SELF_ATTRIBUTE__,
    annotations.OpenTupleAttribute(
        base=tuple[int, *tuple[int, ...]],
        leading=(annotations.IntegerAttribute(),),
        variadic=annotations.IntegerAttribute(),
        trailing=(),
    ),
    annotations.PathAttribute(),
    annotations.SequenceAttribute(base=Sequence[int], values=annotations.IntegerAttribute()),
    annotations.SetAttribute(base=Set[int], values=annotations.IntegerAttribute()),
    annotations.StrEnumAttribute(base=_Color),
    annotations.StringAttribute(),
    annotations.TimeAttribute(),
    annotations.TimedeltaAttribute(),
    annotations.TupleAttribute(base=tuple[int], values=(annotations.IntegerAttribute(),)),
    annotations.TypedDictAttribute(base=_ItemDict, attributes={"inner": _Item.__SELF_ATTRIBUTE__}),
    annotations.UUIDAttribute(),
    annotations.UnionAttribute(
        base=int | str,
        alternatives=(annotations.IntegerAttribute(), annotations.StringAttribute()),
    ),
    annotations.ValidableAttribute(
        attribute=annotations.IntegerAttribute(),
        validating=lambda value: value,
    ),
)


def test_every_attribute_class_is_extended_or_refused() -> None:
    covered: set[str] = {type(attribute).__name__ for attribute in _EVERY_ATTRIBUTE}
    assert covered == {name for name in annotations.__all__ if name.endswith("Attribute")}

    steps: Sequence[Callable[[Any], object]] = (
        lambda attribute: path_module._attribute_step(attribute, "name", _Tree._),  # ty: ignore[invalid-argument-type]  # noqa: SLF001
        lambda attribute: path_module._item_step(attribute, 0, _Tree._),  # ty: ignore[invalid-argument-type]  # noqa: SLF001
        lambda attribute: path_module._item_step(attribute, "inner", _Tree._),  # ty: ignore[invalid-argument-type]  # noqa: SLF001
    )
    for attribute in _EVERY_ATTRIBUTE:
        for step in steps:
            try:
                step(attribute)

            except TypeError, AttributeError:
                pass  # refused when built


class _Held[T](State):
    value: T


class _Counting(type):
    checks: int = 0

    @override
    def __instancecheck__(cls, instance: object) -> bool:
        _Counting.checks += 1
        return super().__instancecheck__(instance)


class _Counted(metaclass=_Counting):
    pass


class _CountedSub(_Counted):
    pass


def test_path_reads_do_not_validate_the_content_of_a_generic_subject() -> None:
    held: _Held[Any] = _Held[Any](value=_CountedSub())
    path = _Held[_Counted]._.value
    _Counting.checks = 0

    assert path(held) is held.value  # ty: ignore[not-callable]
    assert path(held, _Counted()).value is not held.value  # ty: ignore[not-callable]
    assert _Counting.checks == 0
    with raises(TypeError):
        path(_Item())  # ty: ignore[not-callable]
