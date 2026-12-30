import json
import sys
import types
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Generic, TypeAliasType, TypeVar

import pytest

from haiway import State, ValidationError
from haiway.attributes import annotations

type Forest = Sequence[ATree]


class ATree(State):
    value: int
    children: Forest = ()


type GenericForest[V] = Sequence[GTree[V]]


class GTree[V](State):
    value: V
    children: GenericForest[V] = ()


# the parameter of the alias is not the one of the class
type Renamed[X] = Sequence[RTree[X]]


class RTree[V](State):
    value: V
    children: Renamed[V] = ()


NESTED: Mapping[str, Any] = {"value": 2, "children": [{"value": 3}]}
INVALID: Mapping[str, Any] = {"value": "x"}


def test_a_class_referring_to_itself_through_an_alias() -> None:
    tree_type: Any = ATree

    tree: Any = tree_type(value=1, children=(NESTED,))

    assert type(tree.children[0]) is ATree
    assert type(tree.children[0].children[0]) is ATree
    with pytest.raises(ValidationError, match=r"children\[0\]\.value"):
        tree_type(value=1, children=(INVALID,))


def test_a_class_referring_to_itself_through_an_alias_converts() -> None:
    tree: Any = ATree.from_mapping({"value": 1, "children": [NESTED]})

    assert ATree.from_json(tree.to_json()) == tree
    assert ATree.from_mapping(tree.to_mapping()) == tree
    assert type(ATree.from_json(tree.to_json()).children[0]) is ATree
    with pytest.raises(ValueError, match="Failed to decode"):
        ATree.from_json(json.dumps({"value": 1, "children": [INVALID]}))


def test_schema_of_a_class_referring_to_itself_through_an_alias() -> None:
    schema: str = ATree.json_schema()

    assert '"$anchor": "ATree"' in schema
    assert '"$ref": "#ATree"' in schema


@pytest.mark.parametrize("generic", [GTree, RTree], ids=["same parameter", "renamed parameter"])
def test_a_generic_class_referring_to_itself_through_a_generic_alias(
    generic: Any,  # noqa: ANN401 - specialized at runtime
) -> None:
    specialized: Any = generic[int]
    unspecialized: Any = generic

    tree: Any = specialized(value=1, children=(NESTED,))

    assert type(tree.children[0]) is specialized
    assert type(tree.children[0].children[0]) is specialized
    assert type(unspecialized(value="a", children=(NESTED,)).children[0]) is unspecialized
    with pytest.raises(ValidationError, match=r"children\[0\]\.value"):
        specialized(value=1, children=(INVALID,))


@pytest.mark.parametrize("generic", [GTree, RTree], ids=["same parameter", "renamed parameter"])
def test_a_generic_class_referring_to_itself_through_a_generic_alias_converts(
    generic: Any,  # noqa: ANN401 - specialized at runtime
) -> None:
    specialized: Any = generic[int]
    tree: Any = specialized(value=1, children=(NESTED,))
    schema: Mapping[str, Any] = json.loads(specialized.json_schema())

    assert specialized.from_json(tree.to_json()) == tree
    assert specialized.from_mapping(tree.to_mapping()) == tree
    assert type(specialized.from_json(tree.to_json()).children[0]) is specialized
    with pytest.raises(ValueError, match="Failed to decode"):
        specialized.from_json(json.dumps({"value": 1, "children": [INVALID]}))

    assert f"#{schema['$anchor']}" in json.dumps(schema)
    assert schema["$anchor"] == f"{generic.__name__}_int_"


# the classes of these aliases are declared where they are refused or by a test - what
# the aliases refer to is not a name of this module, which only type checking needs to know
if TYPE_CHECKING:

    class Swapped[A, B](State): ...

    class PolyNode[V](State): ...

    class ClosedNode[V](State): ...

    class Repeated[V](State): ...

    class OldPair[A, B](State): ...

    class OtherNode[V](State): ...


type Kids[X, Y] = Sequence[Swapped[X, Y]]
type Poly[X] = Sequence[PolyNode[Sequence[X]]]
type Closed[X] = Sequence[ClosedNode[int]]
type Two[X, Y] = Sequence[Repeated[X]]

GENERIC: Any = Generic
SEQUENCE: Any = Sequence

# an alias of the old style, sharing its type parameters with the class it refers to
OldA = TypeVar("OldA")
OldB = TypeVar("OldB")
OldParameters: Any = GENERIC[OldA, OldB]
OldKids = TypeAliasType(  # noqa: UP040 - the old style is what is under test
    "OldKids",
    Sequence["OldPair[OldA, OldB]"],
    type_params=(OldA, OldB),
)


def _declare_kids_then_swapped() -> object:
    class Swapped[A, B](State):
        a: A
        b: B
        kids: Kids[A, B] = ()
        swapped: Kids[B, A] = ()

    return Swapped


def _declare_swapped_then_kids() -> object:
    class Swapped[A, B](State):
        a: A
        b: B
        swapped: Kids[B, A] = ()
        kids: Kids[A, B] = ()

    return Swapped


def _declare_swapped_alone() -> object:
    class Swapped[A, B](State):
        a: A
        b: B
        swapped: Kids[B, A] = ()

    return Swapped


def _declare_polymorphic() -> object:
    class PolyNode[V](State):
        value: V
        kids: Poly[V] = ()

    return PolyNode


def _declare_closed() -> object:
    class ClosedNode[V](State):
        value: V
        kids: Closed[V] = ()

    return ClosedNode


@pytest.mark.parametrize(
    "declare",
    [
        _declare_kids_then_swapped,
        _declare_swapped_then_kids,
        _declare_swapped_alone,
        _declare_polymorphic,
        _declare_closed,
    ],
)
def test_other_specializations_through_an_alias_are_refused(declare: Callable[[], Any]) -> None:
    with pytest.raises(TypeError, match="can't be specialized within its own declaration"):
        declare()


def test_an_alias_given_the_own_parameters_is_not_confused_with_one_given_them_swapped() -> None:
    class Swapped[A, B](State):
        a: A
        b: B
        kids: Kids[A, B] = ()

    payload: Mapping[str, Any] = {"a": 2, "b": "y"}
    specialized: Any = Swapped[int, str]

    state: Any = specialized(a=1, b="x", kids=(payload,))

    assert type(state.kids[0]) is specialized


def test_a_parameter_of_the_class_given_to_several_parameters_of_an_alias() -> None:
    class Repeated[V](State):
        value: V
        kids: Two[V, V] = ()

    specialized: Any = Repeated[int]
    tree: Any = specialized(value=1, kids=({"value": 2},))

    assert type(tree.kids[0]) is specialized
    with pytest.raises(ValidationError, match=r"kids\[0\]\.value"):
        specialized(value=1, kids=(INVALID,))


type NestedFor[X] = Sequence[Nesting[X]]
type NestedAlias[Y] = NestedFor[Y]


class Nesting[V](State):
    value: V
    children: NestedAlias[V] = ()


def test_an_alias_of_an_alias_of_the_class() -> None:
    specialized: Any = Nesting[int]
    tree: Any = specialized(value=1, children=(NESTED,))

    assert type(tree.children[0].children[0]) is specialized
    with pytest.raises(ValidationError, match=r"children\[0\]\.value"):
        specialized(value=1, children=(INVALID,))


type Missing = Sequence[Vanishing]


class Vanishing:
    pass


def _declare_broken() -> object:
    class Broken(State):
        children: Missing = ()

    return Broken


def test_an_undefined_name_within_an_alias_is_reported_with_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(sys.modules[__name__], "Vanishing")

    with pytest.raises(NameError, match=r"Vanishing.*Missing"):
        _declare_broken()


def _declare_old_pair(rest: str) -> Any:  # noqa: ANN401 - a class made at runtime
    # declared dynamically, the annotation is what a type checker has no form for
    return types.new_class(
        "OldPair",
        (State, OldParameters),
        {},
        lambda namespace: namespace.update(
            __module__=__name__,
            __annotations__={"a": "OldA", "b": "OldB", "rest": rest},
            rest=(),
        ),
    )


def test_an_alias_sharing_the_type_parameters_of_the_class_is_not_given_them_swapped() -> None:
    with pytest.raises(TypeError, match="can't be specialized within its own declaration"):
        _declare_old_pair("OldKids[OldB, OldA]")


def test_an_alias_sharing_the_type_parameters_of_the_class_works_given_them_in_order() -> None:
    specialized: Any = _declare_old_pair("OldKids[OldA, OldB]")[int, str]
    payload: Mapping[str, Any] = {"a": 2, "b": "t"}

    state: Any = specialized(a=1, b="s", rest=(payload,))

    assert type(state.rest[0]) is specialized
    with pytest.raises(ValidationError):
        specialized(a=1, b="s", rest=({"a": "x", "b": "t"},))


type Level0[W] = W | None
type Level1[W] = tuple[Level0[W], Level0[W]]
type Level2[W] = tuple[Level1[W], Level1[W]]
type Level3[W] = tuple[Level2[W], Level2[W]]
type Level4[W] = tuple[Level3[W], Level3[W]]
type Level5[W] = tuple[Level4[W], Level4[W]]
type Level6[W] = tuple[Level5[W], Level5[W]]
type Level7[W] = tuple[Level6[W], Level6[W]]
type Level8[W] = tuple[Level7[W], Level7[W]]
type Level9[W] = tuple[Level8[W], Level8[W]]
type Level10[W] = tuple[Level9[W], Level9[W]]
type Level11[W] = tuple[Level10[W], Level10[W]]


def test_an_alias_used_twice_by_another_is_resolved_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolutions: list[Any] = []
    resolve: Any = vars(annotations)["_resolve_type_alias"]

    def counting(alias: object, **kwargs: object) -> object:
        resolutions.append(alias)
        return resolve(alias, **kwargs)

    monkeypatch.setattr(annotations, "_resolve_type_alias", counting, raising=True)

    class Chain[V](State):
        chained: Level11[V]

    assert Chain is not None
    assert len(resolutions) <= 2 * 12


class Entry(State):
    n: int


type Entries = Sequence["Entry"]


def test_type_parameters_of_the_class_do_not_shadow_names_within_an_alias() -> None:
    class Shadowing[Entry](State):  # the parameter is named as a class of the module
        first: Entry
        entries: Entries = ()

    specialized: Any = Shadowing[str]

    state: Any = specialized(first="a", entries=({"n": 1},))

    assert type(state.entries[0]) is Entry


class Namespace:
    attribute = int


type Nonexistent = Sequence[Namespace.attribute]


def _declare_nonexistent() -> object:
    class Broken(State):
        children: Nonexistent = ()

    return Broken


def test_a_missing_attribute_within_an_alias_is_reported_with_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(Namespace, "attribute")

    with pytest.raises(AttributeError, match=r"attribute.*Nonexistent"):
        _declare_nonexistent()


def _declare_old_pair_after(direct: tuple[str, Any], rest: str) -> Any:  # noqa: ANN401 - a class made at runtime
    # a reference to the class made in order, then the alias which is the one under test
    return types.new_class(
        "OldPair",
        (State, OldParameters),
        {},
        lambda namespace: namespace.update(
            __module__=__name__,
            __annotations__={"a": "OldA", "b": "OldB", "direct": direct[0], "rest": rest},
            direct=direct[1],
            rest=(),
        ),
    )


# plain aliases of the old style referring to the class by its own parameters - made by a
# function, a type checker has no form for what they say
def _old_alias(
    name: str,
    value: object,
    *parameters: object,
    constructor: Callable[..., object] = TypeAliasType,
) -> object:
    return constructor(name, value, type_params=parameters)


OldPlain: Any = _old_alias("OldPlain", SEQUENCE["OldPair[OldA, OldB]"])
OldChain: Any = _old_alias("OldChain", SEQUENCE[OldPlain])
OldThroughPlain: Any = _old_alias("OldThroughPlain", SEQUENCE[OldPlain], OldA, OldB)

# a field preceding the use of the alias, as its annotation and its default
PRECEDING_REFERENCES: Sequence[tuple[str, Any]] = (
    ("Sequence[OldPair[OldA, OldB]]", ()),
    ("OldPlain", ()),
    ("OldChain", ()),
    ("OldKids[OldA, OldB]", ()),
)


@pytest.mark.parametrize(
    "direct",
    [("OldPair[OldA, OldB]", None), *PRECEDING_REFERENCES],
)
def test_an_alias_given_the_own_parameters_swapped_is_refused_after_a_reference_in_order(
    direct: tuple[str, Any],
) -> None:
    with pytest.raises(TypeError, match="can't be specialized within its own declaration"):
        _declare_old_pair_after(direct, "OldKids[OldB, OldA]")


def test_an_alias_of_a_plain_alias_given_the_own_parameters_swapped_is_refused_after_it() -> None:
    with pytest.raises(TypeError, match="can't be specialized within its own declaration"):
        _declare_old_pair_after(("OldPlain", ()), "OldThroughPlain[OldB, OldA]")


@pytest.mark.parametrize("direct", PRECEDING_REFERENCES)
def test_an_alias_given_the_own_parameters_in_order_works_after_a_reference_in_order(
    direct: tuple[str, Any],
) -> None:
    specialized: Any = _declare_old_pair_after(direct, "OldKids[OldA, OldB]")[int, str]

    state: Any = specialized(a=1, b="s", rest=({"a": 2, "b": "t"},))

    assert type(state.rest[0]) is specialized
    with pytest.raises(ValidationError):
        specialized(a=1, b="s", rest=({"a": "x", "b": "t"},))


def _declare_wide() -> Any:  # noqa: ANN401 - a class made at runtime
    # twenty parameters, each of them given to an alias twice
    count: int = 20
    parameters: str = ", ".join(f"T{index}" for index in range(count))
    alias_parameters: str = ", ".join(f"X{index}, Y{index}" for index in range(count))
    arguments: str = ", ".join(f"T{index}, T{index}" for index in range(count))
    referring: str = ", ".join(f"{'X' if index % 2 else 'Y'}{index}" for index in range(count))
    namespace: dict[str, Any] = {"__name__": __name__, "State": State, "Sequence": Sequence}
    exec(
        f"type WideKids[{alias_parameters}] = Sequence[Wide[{referring}]]\n"
        f"class Wide[{parameters}](State):\n"
        "    value: T0\n"
        f"    kids: WideKids[{arguments}] = ()\n",
        namespace,
    )
    return namespace["Wide"]


def test_a_class_with_many_parameters_each_given_to_an_alias_twice() -> None:
    specialized: Any = _declare_wide()[*(int,) * 20]

    tree: Any = specialized(value=1, kids=({"value": 2, "kids": ({"value": 3},)},))

    assert type(tree.kids[0].kids[0]) is specialized
    with pytest.raises(ValidationError, match=r"kids\[0\]\.value"):
        specialized(value=1, kids=(INVALID,))


# recursive generic aliases given their arguments

type Tree[T] = T | Sequence[Tree[T]]
type JSONish[T] = T | Sequence[JSONish[T]] | Mapping[str, JSONish[T]]
type Nest[T] = T | Nest[Sequence[T]]  # ty: ignore[cyclic-type-alias-definition]
type Swap[A, B] = A | Sequence[Swap[B, A]]
type Rows[*Ts] = tuple[*Ts] | Sequence[Rows[*Ts]]
type Calls[**P] = Callable[P, int] | Sequence[Calls[P]]
type _Inner[U] = Sequence[U]
type _Outer[U] = _Inner[U]
type ForwardedTree[T] = T | _Outer[ForwardedTree[T]]
type DefaultedTree[T, U = Mapping[str, int]] = T | Sequence[DefaultedTree[T]]
type DerivedTree[T, U = T] = T | Sequence[DerivedTree[T]]
type ConstrainedTree[T: (int, str)] = T | Sequence[ConstrainedTree]
type DefaultTree[T = list[int]] = T | Sequence[DefaultTree]
type Retyped[T] = T | Sequence[Retyped[int]]
OldT = TypeVar("OldT")
OldTree: Any = _old_alias("OldTree", OldT | SEQUENCE["OldTree[OldT]"], OldT)


def _holder(**annotations: object) -> object:
    return types.new_class(
        "Holder",
        (State,),
        {},
        lambda namespace: namespace.update(__module__=__name__, __annotations__=annotations),
    )


@pytest.mark.parametrize(
    ("annotations", "accepted", "refused"),
    [
        pytest.param(
            {"ints": Tree[int], "texts": Tree[str]},
            {"ints": (1, (2, (3,))), "texts": ("a", ("b",))},
            [{"ints": ("a",), "texts": "a"}, {"ints": 1, "texts": (1,)}],
            id="two-arguments",
        ),
        pytest.param(
            {"tree": Tree[Tree[int]]},
            {"tree": (1, ((2,),))},
            [{"tree": ("a",)}],
            id="of-itself",
        ),
        pytest.param(
            {"json": JSONish[int]},
            {"json": {"a": (1, {"b": 2})}},
            [{"json": {"a": ("x",)}}, {"json": {1: 1}}],
            id="json",
        ),
        pytest.param(
            {"tree": OldTree[int]},
            {"tree": (1, (2,))},
            [{"tree": ("a",)}],
            id="old-style",
        ),
        pytest.param(
            {"swap": Swap[int, int]},
            {"swap": (1, (2,))},
            [{"swap": ("a",)}],
            id="same-arguments-swapped",
        ),
        pytest.param(
            {"rows": Rows[int, str]},
            {"rows": ((1, "a"), ((2, "b"),))},
            [{"rows": ((1, 2),)}, {"rows": (1,)}],
            id="variadic",
        ),
        pytest.param(
            {"tree": Tree},
            {"tree": {"any": ["value"]}},
            [],
            id="not-specialized",
        ),
        pytest.param(
            {"tree": ForwardedTree[int]},
            {"tree": (1, (2, (3,)))},
            [{"tree": ("a",)}, {"tree": ({"a": 1},)}],
            id="given-to-an-alias-of-an-alias",
        ),
        pytest.param(
            {"tree": DefaultedTree[str]},
            {"tree": ("a", ("b",))},
            [{"tree": (1,)}, {"tree": ({"a": 1},)}],
            id="defaulted-parameter",
        ),
        pytest.param(
            {"tree": DerivedTree[list[int]]},
            {"tree": ([1, 2], [[3]])},
            [{"tree": (["a"],)}, {"tree": ({"a": 1},)}],
            id="default-of-the-parameter-before",
        ),
        pytest.param(
            {"swap": Swap[list[int], list[int]]},
            {"swap": ([1], [[2]])},
            [{"swap": (["a"],)}, {"swap": ({"a": 1},)}],
            id="equal-arguments-swapped",
        ),
        pytest.param(
            {"swap": Swap[Tree[int], Tree[int]]},
            {"swap": (1, ((2,),))},
            [{"swap": ("a",)}, {"swap": ({"a": 1},)}],
            id="equal-recursive-arguments-swapped",
        ),
        pytest.param(
            {"swap": Swap[Tree[list[int]], Tree[list[int]]]},
            {"swap": ([1], [[[2]]])},
            [{"swap": (["a"],)}, {"swap": ({"a": 1},)}],
            id="equivalent-recursive-arguments-swapped",
        ),
        pytest.param(
            {"tree": ConstrainedTree},
            {"tree": (1, ("a",))},
            [{"tree": (None,)}, {"tree": ({"a": 1},)}],
            id="not-specialized-constrained",
        ),
        pytest.param(
            {"tree": DefaultTree},
            {"tree": ([1], [[2]])},
            [{"tree": (["a"],)}, {"tree": ({"a": 1},)}],
            id="not-specialized-default",
        ),
    ],
)
def test_a_recursive_generic_alias_given_its_arguments(
    annotations: Mapping[str, Any],
    accepted: Mapping[str, Any],
    refused: Sequence[Mapping[str, Any]],
) -> None:
    holder: Any = _holder(**annotations)

    state: Any = holder(**accepted)

    assert holder.from_json(state.to_json()) == state
    for values in refused:
        with pytest.raises(ValidationError):
            holder(**values)


def _call(value: int, /) -> int:
    return value


def test_a_recursive_alias_of_a_signature_given_its_arguments() -> None:
    holder: Any = _holder(calls=Calls[[int]])

    assert holder(calls=(_call, (_call,))).calls == (_call, (_call,))
    with pytest.raises(ValidationError):
        holder(calls=(lambda: 1,))


def test_a_recursive_generic_alias_given_a_parameter_of_the_class() -> None:
    class GenericTree[V](State):
        tree: Tree[V]

    specialized: Any = GenericTree[int]
    unspecialized: Any = GenericTree

    assert specialized(tree=(1, (2,))).tree == (1, (2,))
    assert unspecialized(tree=("a", (1,))).tree == ("a", (1,))
    with pytest.raises(ValidationError):
        specialized(tree=("a",))


type Through[T] = Sequence[Standing[T]] | Sequence[Standing[str]] | int
type Standing[T] = Through[T]


@pytest.mark.parametrize(
    ("annotation", "name"),
    [
        pytest.param(Nest[int], "Nest", id="nested"),
        pytest.param(Swap[int, str], "Swap", id="swapped"),
        pytest.param(Swap[Tree[int], Tree[str]], "Swap", id="swapped-aliases"),
        pytest.param(Retyped[str], "Retyped", id="concrete"),
        # the other arguments reach Through by Standing, which stands for Through itself and
        # was resolved before - it is Through which is given them within its own value
        pytest.param(Through[int], "Through", id="through-an-alias"),
    ],
)
def test_a_generic_alias_given_other_arguments_within_its_own_value_is_refused(
    annotation: object,
    name: str,
) -> None:
    with pytest.raises(TypeError, match=f"{name} can't be given other arguments within its own"):
        _holder(value=annotation)


type OtherForest[V] = Sequence[OtherNode[V]]


def _declare_other_node() -> object:
    class OtherNode[V](State):
        value: V
        children: OtherForest[int] = ()

    return OtherNode


def test_a_generic_alias_of_the_class_given_a_concrete_argument_is_refused() -> None:
    with pytest.raises(TypeError, match="can't be specialized within its own declaration"):
        _declare_other_node()


class _Box[V](State):
    value: V


type _Boxed[V] = _Box[V]
type BoxedJSON = int | Sequence[_Boxed[BoxedJSON]]
type BoxedTree[T] = T | _Boxed[BoxedTree[T]]


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(BoxedJSON, id="plain-alias"),
        pytest.param(BoxedTree[int], id="generic-alias"),
    ],
)
def test_a_generic_class_given_an_alias_within_its_own_value_through_another_is_refused(
    annotation: object,
) -> None:
    with pytest.raises(TypeError, match="_Box can't be specialized with type alias"):
        _holder(value=annotation)


class _SelfBox[V](State):
    value: V


class _SelfNumberBox[V: int](State):
    value: V


type SelfBoxed = str | Sequence[_SelfBox[SelfBoxed]]
type SelfNumberBoxed = int | Sequence[_SelfNumberBox[SelfNumberBoxed]]  # ty: ignore[invalid-type-arguments]


@pytest.mark.parametrize(
    "declare",
    [
        pytest.param(lambda: _SelfBox[SelfBoxed], id="specialized"),
        pytest.param(lambda: _holder(value=SelfBoxed), id="attribute"),
        pytest.param(lambda: _SelfNumberBox[SelfNumberBoxed], id="bounded"),  # ty: ignore[invalid-type-arguments]
    ],
)
def test_a_state_given_an_alias_holding_that_specialization_is_refused(
    declare: Callable[[], Any],
) -> None:
    with pytest.raises(TypeError, match="refers to that specialization within itself"):
        declare()

    # nothing is left cached for the variant which was not made
    assert (SelfBoxed,) not in vars(_SelfBox)["__SPECIALIZATIONS__"]
    assert (SelfNumberBoxed,) not in vars(_SelfNumberBox)["__SPECIALIZATIONS__"]
