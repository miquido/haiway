from collections.abc import Callable, Mapping, Sequence
from types import new_class
from typing import Annotated, Any, NotRequired, TypeAliasType, TypedDict

import pytest

from haiway import Description, Function
from haiway.attributes import native
from haiway.attributes.annotations import (
    AliasAttribute,
    CustomAttribute,
    MappingAttribute,
    ObjectAttribute,
    SequenceAttribute,
    SetAttribute,
    TupleAttribute,
    TypedDictAttribute,
    UnionAttribute,
    ValidableAttribute,
    resolve_attribute,
)
from haiway.attributes.state import State
from haiway.attributes.validation import ValidationError
from haiway.types import Alias


class ParameterArraySpecification(TypedDict, total=False):
    items: NotRequired[ParameterSpecification]


class ParameterObjectSpecification(TypedDict, total=False):
    oneOf: NotRequired[Sequence[ParameterSpecification]]


type ParameterSpecification = ParameterArraySpecification | ParameterObjectSpecification | str


class ParameterContainer(State):
    parameters: Sequence[ParameterSpecification]


def _collect_parameter_aliases(  # noqa: C901, PLR0911, PLR0912
    attribute: object,
    visited: set[int],
) -> list[AliasAttribute]:
    attribute_id = id(attribute)
    if attribute_id in visited:
        return []

    visited.add(attribute_id)

    if isinstance(attribute, AliasAttribute):
        aliases: list[AliasAttribute] = [attribute]
        resolved = getattr(attribute, "_resolved", None)
        if resolved is not None:
            aliases.extend(_collect_parameter_aliases(resolved, visited))
        return aliases

    if isinstance(attribute, SequenceAttribute | SetAttribute):
        return _collect_parameter_aliases(attribute.values, visited)

    if isinstance(attribute, UnionAttribute):
        collected: list[AliasAttribute] = []
        for alternative in attribute.alternatives:
            collected.extend(_collect_parameter_aliases(alternative, visited))
        return collected

    if isinstance(attribute, TupleAttribute):
        collected: list[AliasAttribute] = []
        for element in attribute.values:
            collected.extend(_collect_parameter_aliases(element, visited))
        return collected

    if isinstance(attribute, MappingAttribute):
        collected_keys = _collect_parameter_aliases(attribute.keys, visited)
        collected_values = _collect_parameter_aliases(attribute.values, visited)
        return [*collected_keys, *collected_values]

    if isinstance(attribute, TypedDictAttribute | ObjectAttribute):
        collected: list[AliasAttribute] = []
        for child in attribute.attributes.values():
            collected.extend(_collect_parameter_aliases(child, visited))
        for parameter in attribute.parameters:
            collected.extend(_collect_parameter_aliases(parameter, visited))
        return collected

    if isinstance(attribute, CustomAttribute):
        collected: list[AliasAttribute] = []
        for parameter in attribute.parameters:
            collected.extend(_collect_parameter_aliases(parameter, visited))
        return collected

    if isinstance(attribute, ValidableAttribute):
        return _collect_parameter_aliases(attribute.attribute, visited)

    return []


def test_recursive_aliases_are_resolved() -> None:
    state_attribute = ParameterContainer.__SELF_ATTRIBUTE__

    parameters_attribute = state_attribute.attributes["parameters"]
    assert isinstance(parameters_attribute, SequenceAttribute)

    # Exercising validation triggers alias usage deep within the annotation graph.
    native.validate(native.compile(parameters_attribute), [{"oneOf": [{"items": "value"}]}])

    aliases = _collect_parameter_aliases(parameters_attribute, set())
    unresolved = [
        alias
        for alias in aliases
        if alias.alias == "ParameterSpecification" and getattr(alias, "_resolved", None) is None
    ]

    assert not unresolved

    parameter_aliases = [alias for alias in aliases if alias.alias == "ParameterSpecification"]
    assert parameter_aliases  # sanity check: alias exists in the structure
    for alias in parameter_aliases:
        assert isinstance(alias.resolved, UnionAttribute)


type AnnotatedTree = Sequence[Annotated["AnnotatedTree", Alias("children")]] | int


def test_recursive_alias_with_annotated_element_is_refused() -> None:
    # `Annotated` is only ever the whole annotation, which a recursive alias can't have
    # as it refers to itself within the elements of its own value
    with pytest.raises(TypeError, match="outermost"):
        resolve_attribute(
            AnnotatedTree,
            module=__name__,
            resolved_parameters={},
        )


class _GenericBox[T](TypedDict):
    value: T


class _GenericBoxes(State):
    number: _GenericBox[int]
    text: _GenericBox[str]


def test_generic_typed_dict_validates_type_arguments() -> None:
    _GenericBoxes(number={"value": 1}, text={"value": "x"})

    with pytest.raises(ValidationError):
        _GenericBoxes(number={"value": "x"}, text={"value": "x"})  # ty: ignore[invalid-argument-type]

    with pytest.raises(ValidationError):
        _GenericBoxes(number={"value": 1}, text={"value": 1})  # ty: ignore[invalid-argument-type]


# two TypedDicts of the same name in the same module, one holding the other
_InnerPayload: Any = TypedDict("_Payload", {"text": str})
_OuterPayload: Any = TypedDict("_Payload", {"number": int, "inner": _InnerPayload})


def test_typed_dicts_of_the_same_name_are_not_taken_for_one_another() -> None:
    holder: Any = _holder(_OuterPayload)

    assert holder(v={"number": 1, "inner": {"text": "a"}}).v == {
        "number": 1,
        "inner": {"text": "a"},
    }
    assert _refuses(holder, {"number": 1, "inner": {"text": 1}})
    assert _refuses(holder, {"number": 1, "inner": {"number": 2, "inner": {"text": "a"}}})


class _Named:
    pass


def test_a_class_of_the_same_name_as_the_state_holding_it_is_not_taken_for_it() -> None:
    def body(namespace: dict[str, Any]) -> None:
        namespace["__module__"] = __name__
        namespace["__annotations__"] = {"v": _Named}

    holder: Any = new_class("_Named", (State,), {}, body)
    value: _Named = _Named()

    assert holder(v=value).v is value


def _inner_value() -> TypeAliasType:
    type Value = str
    return Value


_InnerValue: Any = _inner_value()


def _outer_value() -> TypeAliasType:
    type Value = int | Sequence[_InnerValue]
    return Value


def test_type_aliases_of_the_same_name_are_not_taken_for_one_another() -> None:
    holder: Any = _holder(_outer_value())

    assert holder(v=1).v == 1
    assert holder(v=("a",)).v == ("a",)
    assert _refuses(holder, (1,))


class _Described(TypedDict):
    plain: Annotated[_DescribedTree, Description("plain")]
    optional: NotRequired[Annotated[_DescribedTree, Description("optional")]]


type _DescribedTree = str | _Described


def test_a_recursive_alias_annotated_again_keeps_its_first_annotations() -> None:
    described: Any = _holder(_DescribedTree).__SELF_ATTRIBUTE__.attributes["v"]
    typed_dict: Any = next(
        alternative
        for alternative in described.alternatives
        if isinstance(alternative, TypedDictAttribute)
    )

    assert typed_dict.attributes["plain"].description == "plain"
    assert typed_dict.attributes["optional"].description == "optional"
    assert not typed_dict.attributes["optional"].required


# generic type aliases given their arguments where they are used


class _Box[T](State):
    value: T


type _Items[T] = Sequence[T]
type _GenericList[T] = list[T]
type _Pairs[K, V] = Mapping[K, V]
type _Optional[T] = T | None
type _Bare[T] = T
type _ItemsOfItems[T] = _Items[T]
type _Unused[T, U] = Sequence[T]
type _Default[T = int] = Sequence[T]
type _PairDefault[K, V = K] = Mapping[K, V]
type _Variadic[*Ts] = tuple[*Ts]
type _VariadicDefault[*Ts = *tuple[int, str]] = tuple[*Ts]
type _Signature[**P, R] = Callable[P, R]
type _SignatureDefault[**P = [int, str]] = Callable[P, int]
type _Boxed[T] = _Box[T]
type _Number[T: int] = Sequence[T]
type _Choice[T: (int, str)] = Sequence[T]
type _Text = str
type _DescribedText = Annotated[str, Description("text")]
# recursive aliases given to a bounded parameter, directly or through a parameter of another
# alias - each satisfies the bound only when what is not its recursive use does
type _Nested[T: int | tuple[Any, ...]] = tuple[T, ...]
type _NestedOf[X] = _Nested[X]  # ty: ignore[invalid-type-arguments]
type _IntTree = int | _Nested[_IntTree]
type _IntTreeOf = int | _NestedOf[_IntTreeOf]
type _TextTree = str | _Nested[_TextTree]  # ty: ignore[invalid-type-arguments]
type _TextTreeOf = str | _NestedOf[_TextTreeOf]
type _NestedTree[T] = T | _NestedOf[_NestedTree[T]]
type _IntRows[*Ts] = int | _NestedOf[_IntRows[*Ts]]
type _TextRows[*Ts] = str | _NestedOf[_TextRows[*Ts]]
type _IntCalls[**P] = int | _NestedOf[_IntCalls[P]]
type _TextCalls[**P] = str | _NestedOf[_TextCalls[P]]
type _Identity[T] = T


def _holder(annotation: object, /) -> Any:  # noqa: ANN401 - a class made at runtime
    def body(namespace: dict[str, Any]) -> None:
        namespace["__module__"] = __name__
        namespace["__annotations__"] = {"v": annotation}

    return new_class("Holder", (State,), {}, body)


def _refuses(holder: Callable[..., object], value: object, /) -> bool:
    try:
        holder(v=value)

    except ValidationError:
        return True

    return False


def _one(value: int, /) -> int:
    return value


def _two(first: int, second: str, /) -> int:
    return first


def _none() -> int:
    return 0


@pytest.mark.parametrize(
    ("annotation", "accepted", "refused"),
    [
        pytest.param(_Items[int], [(1, 2), ()], [("a",), 1], id="items"),
        pytest.param(_GenericList[int], [(1,)], [("a",)], id="list"),
        pytest.param(_Pairs[str, int], [{"a": 1}], [{"a": "b"}, {1: 1}], id="pairs"),
        pytest.param(_Optional[int], [None, 1], ["a"], id="optional"),
        pytest.param(_Bare[int], [1], ["a", None], id="bare"),
        pytest.param(Sequence[_Items[int]], [((1,),)], [(("a",),)], id="nested"),
        pytest.param(_Items[int] | None, [None, (1,)], [("a",)], id="union"),
        pytest.param(_Items[_Items[int]], [((1,),)], [(("a",),), (1,)], id="of-itself"),
        pytest.param(_ItemsOfItems[int], [(1,)], [("a",)], id="alias-of-alias"),
        pytest.param("_Items[int]", [(1,)], [("a",)], id="string"),
        pytest.param(_Unused[int, str], [(1,)], [("a",)], id="unused-parameter"),
        pytest.param(_Default, [(1,)], [("a",)], id="default-bare"),
        pytest.param(_Default[str], [("a",)], [(1,)], id="default-given"),
        pytest.param(_PairDefault[str], [{"a": "b"}], [{"a": 1}], id="default-of-parameter"),
        pytest.param(_PairDefault, [{1: "a"}], [1], id="default-of-parameter-bare"),
        pytest.param(_VariadicDefault, [(1, "a")], [("a", 1), (1,)], id="variadic-default-bare"),
        pytest.param(_VariadicDefault[bytes], [(b"x",)], [(1,), (b"x", b"y")], id="variadic-given"),
        pytest.param(_VariadicDefault[()], [()], [(1, "a")], id="variadic-default-empty"),
        pytest.param(_Variadic[()], [()], [(1,)], id="variadic-empty"),
        pytest.param(_Variadic, [(), (1, "a")], [1], id="variadic-bare"),
        pytest.param(
            _Variadic[int, *tuple[str, ...]],
            [(1,), (1, "a", "b")],
            [("a",), (1, 2)],
            id="variadic-open",
        ),
        pytest.param(_Variadic[*tuple[int, ...]], [(), (1, 2)], [("a",)], id="variadic-unbounded"),
        pytest.param(_Signature[[int], str], [_one], [_none, _two], id="signature"),
        pytest.param(_Signature[..., int], [_one, _none, _two], [1], id="signature-any"),
        pytest.param(_SignatureDefault, [_two], [_one, _none], id="signature-default"),
        pytest.param(_Boxed[int], [{"value": 1}], [{"value": "a"}], id="state"),
        pytest.param(_Items[_Box[int]], [({"value": 1},)], [({"value": "a"},)], id="of-state"),
        pytest.param(_Number[int], [(1,)], [("a",)], id="bound-satisfied"),
        pytest.param(_IntTree, [(1, (2,))], [("a",)], id="bound-satisfied-recursive"),
        pytest.param(_IntTreeOf, [(1, (2,))], [("a",)], id="bound-satisfied-recursive-passed"),
        pytest.param(_NestedTree[int], [(1, (2,))], [("a",)], id="bound-satisfied-generic"),
        pytest.param(_IntRows[str], [(1, (2,))], [("a",)], id="bound-satisfied-variadic"),
        pytest.param(_IntCalls[[str]], [(1, (2,))], [("a",)], id="bound-satisfied-signature"),
        pytest.param(_Number[_Identity[int]], [(1,)], [("a",)], id="bound-satisfied-identity"),
        pytest.param(_Choice, [(1, "a")], [(1.5,)], id="constrained-bare"),
        pytest.param(_Choice[str], [("a",)], [(1,)], id="constrained"),
    ],
)
def test_a_generic_alias_given_its_arguments(
    annotation: object,
    accepted: Sequence[Any],
    refused: Sequence[Any],
) -> None:
    holder: Any = _holder(annotation)

    for value in accepted:
        holder(v=value)

    for value in refused:
        assert _refuses(holder, value), value


def test_a_generic_alias_written_as_a_string_given_other_arguments_in_one_class() -> None:
    class Holder(State):
        numbers: _Items[int]
        texts: _Items[str]

    holder: Any = Holder

    assert holder(numbers=(1,), texts=("a",)).texts == ("a",)
    with pytest.raises(ValidationError):
        holder(numbers=(1,), texts=(1,))


def test_a_generic_alias_converts_what_it_is_given() -> None:
    holder: Any = _holder(_Items[_Box[int]])

    state: Any = holder(v=({"value": 1},))

    assert type(state.v[0]) is _Box[int]
    assert holder.from_json(state.to_json()) == state


# declared by the tests, which see what the declaration raises
def _list_of() -> Any:  # noqa: ANN401 - a class made at runtime
    class ListOf[V](State):
        f: _Items[V]

    return ListOf


def _reordered() -> Any:  # noqa: ANN401 - a class made at runtime
    class Reordered[T, U](State):
        f: _Pairs[U, T]

    return Reordered[int, str]


def _mixed() -> Any:  # noqa: ANN401 - a class made at runtime
    class Mixed[T](State):
        f: _Pairs[str, T]

    return Mixed[int]


def _keyed_by() -> Any:  # noqa: ANN401 - a class made at runtime
    class KeyedBy[K](State):  # named as the parameter of the alias
        f: _Pairs[str, K]

    return KeyedBy[int]


@pytest.mark.parametrize(
    ("declare", "accepted", "refused"),
    [
        pytest.param(lambda: _list_of()[int], (1,), ("a",), id="parameter"),
        pytest.param(_reordered, {"a": 1}, {1: "a"}, id="reordered"),
        pytest.param(_mixed, {"a": 1}, {"a": "b"}, id="mixed"),
        pytest.param(_keyed_by, {"a": 1}, {"a": "b"}, id="named-as-the-alias-parameter"),
    ],
)
def test_a_generic_alias_given_a_parameter_of_the_class(
    declare: Callable[[], Any],
    accepted: object,
    refused: object,
) -> None:
    specialized: Any = declare()

    assert specialized(f=accepted).f == accepted
    with pytest.raises(ValidationError):
        specialized(f=refused)


def test_a_generic_alias_given_a_parameter_of_an_unspecialized_class() -> None:
    unspecialized: Any = _list_of()

    assert unspecialized(f=("a", 1)).f == ("a", 1)


def test_a_bare_alias_is_not_given_a_parameter_of_the_class_of_its_name() -> None:
    class Holder[K](State):
        f: _PairDefault

    specialized: Any = Holder[int]

    assert specialized(f={"a": "b"}).f == {"a": "b"}


def test_a_variadic_alias_given_the_variadic_parameter_of_the_class() -> None:
    class Row[*Us](State):
        cells: _Variadic[*Us]

    class Led[*Us](State):
        cells: _Variadic[int, *Us]

    row: Any = Row[int, str]
    led: Any = Led[str]

    assert row(cells=(1, "a")).cells == (1, "a")
    assert led(cells=(1, "a")).cells == (1, "a")
    with pytest.raises(ValidationError):
        row(cells=(1, 2))
    with pytest.raises(ValidationError):
        led(cells=("a", "a"))


def test_an_alias_of_a_signature_given_the_parameters_of_the_class() -> None:
    class Handler[**Q, S](State):
        call: _Signature[Q, S]

    handler: Any = Handler[[int], int]

    assert handler(call=_one).call(1) == 1
    with pytest.raises(ValidationError):
        handler(call=_none)
    with pytest.raises(ValidationError):
        handler(call=_two)


class _Keyed(TypedDict):
    k: _Items[int]


class _GenericKeyed[U](TypedDict):
    k: _Items[U]


def test_a_generic_alias_as_a_key_of_a_typed_dict() -> None:
    class Holder(State):
        plain: _Keyed

    Holder(plain={"k": (1,)})
    with pytest.raises(ValidationError):
        Holder(plain={"k": ("a",)})  # ty: ignore[invalid-argument-type]


def test_a_generic_alias_as_a_key_of_a_generic_typed_dict_given_other_arguments() -> None:
    class Holder(State):
        number: _GenericKeyed[int]
        text: _GenericKeyed[str]

    Holder(number={"k": (1,)}, text={"k": ("a",)})
    with pytest.raises(ValidationError):
        Holder(number={"k": ("a",)}, text={"k": ("a",)})  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        Holder(number={"k": (1,)}, text={"k": (1,)})  # ty: ignore[invalid-argument-type]


def test_a_generic_alias_as_a_parameter_and_the_annotated_return_of_a_function() -> None:
    def function(
        value: _Items[int],
        text: Any,  # noqa: ANN401 - the signature under test
    ) -> Annotated[_Items[str], Description("out")]:
        return (text,)  # ty: ignore[unsound-return]

    validated: Any = Function(function)

    assert validated((1,), "a") == ("a",)
    with pytest.raises(ValidationError):
        validated(("a",), "a")
    with pytest.raises(ValidationError):
        validated((1,), 1)


def test_a_generic_alias_given_a_parameter_of_the_class_against_its_bound() -> None:
    class Holder[V](State):
        f: _Number[V]  # ty: ignore[invalid-type-arguments]

    assert Holder[int](f=(1,)).f == (1,)
    with pytest.raises(TypeError, match="_Number can't be specialized with 'str' - 'T' is bound"):
        Holder[str]


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        pytest.param(_Number[str], "_Number can't be specialized with 'str'", id="bound"),  # ty: ignore[invalid-type-arguments]
        pytest.param(
            _Number[bool],
            "_Number can't be specialized with 'bool' - 'T' is bound to 'int'",
            id="bound-refusing-bool",
        ),
        pytest.param(_Number[_Text], "_Number can't be specialized with '_Text'", id="bound-alias"),  # ty: ignore[invalid-type-arguments]
        pytest.param(
            _Number[_DescribedText],  # ty: ignore[invalid-type-arguments]
            "_Number can't be specialized with '_DescribedText'",
            id="bound-annotated-alias",
        ),
        pytest.param(
            _TextTree,
            "_Nested can't be specialized with '_TextTree'",
            id="bound-recursive-alias",
        ),
        pytest.param(
            _TextTreeOf,
            "_Nested can't be specialized with '_TextTreeOf'",
            id="bound-recursive-alias-passed",
        ),
        pytest.param(
            _NestedTree[str],
            "_Nested can't be specialized with '_NestedTree'",
            id="bound-recursive-generic-alias-passed",
        ),
        pytest.param(
            _TextRows[int],
            "_Nested can't be specialized with '_TextRows'",
            id="bound-recursive-variadic-alias-passed",
        ),
        pytest.param(
            _TextCalls[[int]],
            "_Nested can't be specialized with '_TextCalls'",
            id="bound-recursive-signature-alias-passed",
        ),
        pytest.param(
            _Number[_Identity[str]],  # ty: ignore[invalid-type-arguments]
            "_Number can't be specialized with '_Identity'",
            id="bound-alias-of-its-parameter",
        ),
        pytest.param(_Choice[float], "'T' is constrained to 'int', 'str'", id="constraints"),  # ty: ignore[invalid-type-arguments]
        pytest.param(_Pairs[str], "_Pairs takes 2 type arguments, 1 given", id="arity"),  # ty: ignore[invalid-type-arguments]
        pytest.param(_Variadic[int, ...], "can't be specialized with '...'", id="ellipsis"),  # ty: ignore[invalid-type-form]
        pytest.param(
            _Items[Annotated[int, Description("x")]],
            "Annotated is allowed only as the outermost annotation",
            id="nested-annotated",
        ),
    ],
)
def test_a_generic_alias_given_wrong_arguments_is_refused(annotation: object, message: str) -> None:
    with pytest.raises(TypeError, match=message) as error:
        _holder(annotation)

    assert "in field 'v' of Holder" in (error.value.__notes__ or ())


def test_an_argument_nesting_annotated_is_refused_naming_the_parameter() -> None:
    with pytest.raises(TypeError, match="outermost") as error:
        _holder(Sequence[_Items[Annotated[int, Description("x")]]])

    assert "in type argument 'T' of _Items" in error.value.__notes__
