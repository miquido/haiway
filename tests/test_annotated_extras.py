from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import (
    Annotated,
    Any,
    Final,
    NotRequired,
    Optional,
    Protocol,
    ReadOnly,
    Required,
    TypedDict,
    override,
)

import pytest

from haiway import Function, State
from haiway.attributes import Attribute
from haiway.attributes.annotations import (
    INTEGER_ATTRIBUTE,
    AliasAttribute,
    ObjectAttribute,
    TypedDictAttribute,
    is_annotated,
)
from haiway.attributes.validation import ValidationError, Validator, Verifier
from haiway.types import Alias, Description, Sensitive


def _field(cls: type[State], name: str, /) -> Attribute:
    return next(field for field in cls.__FIELDS__ if field.name == name)


@dataclass(frozen=True)
class Tag:
    name: str


@dataclass(frozen=True)
class Other:
    name: str


class Marker:
    pass


def _identity(value: object) -> object:
    return value


# --- extras are preserved, in order ---------------------------------------------------


def test_extras_keep_declaration_order_among_consumed_markers() -> None:
    first = Tag("first")
    second = Other("second")
    third = Tag("third")

    class Example(State):
        value: Annotated[
            int,
            first,
            Description("described"),
            second,
            Alias("aliased"),
            "text",
            third,
        ]

    attribute: Attribute = _field(Example, "value")
    assert Example.attribute_annotations("value") == (first, second, third)
    assert Example.attribute_annotations("value", Tag) == (first, third)
    assert Example.attribute_annotations("value", Other) == (second,)
    assert Example.attribute_annotations("value", int) == ()
    assert attribute.description == "text"
    assert attribute.alias == "aliased"


def test_attribute_without_extras_has_none() -> None:
    class Example(State):
        value: Annotated[int, Description("described")]
        plain: int

    assert Example.attribute_annotations("value") == ()
    assert Example.attribute_annotations("plain") == ()
    assert Example.attribute_annotations("plain", Tag) == ()


def test_extras_are_kept_with_validator_present() -> None:
    marker = Tag("marker")

    class Example(State):
        value: Annotated[int, marker, Validator(_identity), Other("after")]

    assert Example.attribute_annotations("value") == (marker, Other("after"))
    assert Example.attribute_annotations("value", Tag) == (marker,)
    assert Example(value=1).value == 1


type _Aliased = Annotated[int, Tag("inner")]
type _AliasedTwice = Annotated[_Aliased, Description("outer"), Tag("outer")]


def test_extras_of_alias_come_before_the_outer_ones() -> None:
    class Example(State):
        plain: _Aliased
        outer: Annotated[_Aliased, Description("described"), Other("outer")]
        nested: _AliasedTwice

    assert Example.attribute_annotations("plain") == (Tag("inner"),)
    assert Example.attribute_annotations("outer") == (Tag("inner"), Other("outer"))
    assert _field(Example, "outer").description == "described"
    assert Example.attribute_annotations("nested") == (Tag("inner"), Tag("outer"))


def test_extras_on_recursive_field() -> None:
    marker = Tag("recursive")

    class Node(State):
        value: int
        next: Annotated[Node | None, marker] = None

    assert Node.attribute_annotations("next") == (marker,)
    assert Node.attribute_annotations("value") == ()
    assert Node(value=1, next=Node(value=2)).next == Node(value=2)


def test_extras_on_typeddict_key() -> None:
    marker = Tag("key")

    class Mapped(TypedDict):
        value: Annotated[int, marker, Description("described")]
        other: NotRequired[Annotated[int, Other("other")]]

    class Example(State):
        mapped: Mapped

    root = Example.__SELF_ATTRIBUTE__
    assert isinstance(root, ObjectAttribute)
    mapped = root.attributes["mapped"]
    assert isinstance(mapped, TypedDictAttribute)
    assert mapped.attributes["value"].extras == (marker,)
    assert mapped.attributes["other"].extras == (Other("other"),)
    assert not mapped.attributes["other"].required


def test_extra_class_is_kept_as_is() -> None:
    class Example(State):
        value: Annotated[int, Marker, Marker()]

    extras = Example.attribute_annotations("value")
    assert extras[0] is Marker
    assert isinstance(extras[1], Marker)
    assert Example.attribute_annotations("value", Marker) == (extras[1],)


def test_sensitive_class_is_a_marker_not_an_extra() -> None:
    class Example(State):
        value: Annotated[str, Sensitive, Tag("x")]

    assert Example.attribute_annotations("value") == (Tag("x"),)
    assert _field(Example, "value").redaction is not None


def test_extras_follow_a_generic_specialization() -> None:
    marker = Tag("generic")

    class Box[Value](State):
        value: Annotated[Value, marker]
        label: Annotated[str, Other("label")]

    specialized = Box[int]
    assert specialized.attribute_annotations("value") == (marker,)
    assert specialized.attribute_annotations("label") == (Other("label"),)
    assert specialized(value=1, label="a").value == 1


# --- extras change nothing else -------------------------------------------------------


def test_extras_do_not_change_behavior() -> None:
    class With(State):
        value: Annotated[int | None, Alias("v"), Tag("x"), Verifier(_identity)] = None
        items: Annotated[tuple[int, ...], Other("y")] = ()

    class Without(State):
        value: Annotated[int | None, Alias("v"), Verifier(_identity)] = None
        items: tuple[int, ...] = ()

    assert With.__SPECIFICATION__ == Without.__SPECIFICATION__

    with_instance = With(v=1, items=(1, 2))  # ty: ignore[unknown-argument]
    without_instance = Without(v=1, items=(1, 2))  # ty: ignore[unknown-argument]
    assert with_instance.to_mapping() == without_instance.to_mapping()
    assert with_instance.to_json() == without_instance.to_json()
    assert With.from_mapping({"v": 3, "items": [1]}) == With(v=3, items=(1,))  # ty: ignore[unknown-argument]
    assert With(v=1) == With(v=1)  # ty: ignore[unknown-argument]
    assert With(v=1) != With(v=2)  # ty: ignore[unknown-argument]
    with pytest.raises(ValidationError):
        With(v="text")  # ty: ignore[unknown-argument]


# --- Annotated is only the outermost form ---------------------------------------------

type _Alias = Annotated[int, Tag("alias")]
type _Union = Annotated[int, Tag("alias")] | None


class _Box[Value](State):
    value: Value


_OUTERMOST = r"Annotated is allowed only as the outermost annotation"


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(lambda: Annotated[int, Tag("x")] | None, id="union"),
        pytest.param(lambda: Optional[Annotated[int, Tag("x")]], id="optional"),  # noqa: UP045
        pytest.param(lambda: int | Annotated[str, Tag("x")], id="union-second"),
        pytest.param(lambda: list[Annotated[int, Tag("x")]], id="list"),
        pytest.param(lambda: set[Annotated[int, Tag("x")]], id="set"),
        pytest.param(lambda: dict[str, Annotated[int, Tag("x")]], id="dict-value"),
        pytest.param(lambda: dict[Annotated[str, Tag("x")], int], id="dict-key"),
        pytest.param(lambda: tuple[Annotated[int, Tag("x")], int], id="tuple"),
        pytest.param(lambda: tuple[Annotated[int, Tag("x")], ...], id="tuple-open"),
        pytest.param(lambda: _Box[Annotated[int, Tag("x")]], id="generic-argument"),
        pytest.param(lambda: _Box[Annotated[int, {"k": 1}]], id="generic-argument-unhashable"),
        pytest.param(lambda: _Box[list[Annotated[int, 3]]], id="generic-argument-nested"),
        pytest.param(lambda: list[_Alias], id="container-of-alias"),
        pytest.param(lambda: _Alias | None, id="union-with-alias"),
        pytest.param(lambda: _Union, id="alias-of-union"),
        pytest.param(lambda: list["_Alias"], id="container-of-reference"),
    ],
)
def test_nested_annotated_is_rejected(annotation: Callable[[], object]) -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):
        resolved = annotation()  # a specialized generic resolves its arguments right away

        class Example(State):
            value: resolved  # ty: ignore[invalid-type-form]


def test_nested_annotated_is_rejected_after_outermost_use_of_alias() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Example(State):
            first: _Alias
            second: list[_Alias]


def test_nested_annotated_message_is_actionable() -> None:
    with pytest.raises(TypeError, match=r"outermost") as error:

        class Example(State):
            value: Annotated[int, Tag("x")] | None

    assert "Annotated[int | None" in str(error.value)


def test_nested_annotated_is_rejected_in_typeddict_key() -> None:
    class Mapped(TypedDict):
        value: list[Annotated[int, Tag("x")]]

    with pytest.raises(TypeError, match=_OUTERMOST):

        class Example(State):
            mapped: Mapped


def test_outermost_annotated_is_allowed() -> None:
    class Mapped(TypedDict):
        value: NotRequired[Annotated[int, Tag("x")]]

    class Example(State):
        plain: _Alias
        wrapped: Annotated[_Alias, Description("described")]
        optional: Annotated[int | None, Tag("x")] = None
        mapped: Mapped

    assert Example.attribute_annotations("plain") == (Tag("alias"),)
    assert Example.attribute_annotations("wrapped") == (Tag("alias"),)
    assert Example.attribute_annotations("optional") == (Tag("x"),)


def test_alias_attribute_extras_before_and_after_resolution() -> None:
    alias = AliasAttribute(type_alias="T", module=__name__, annotations=(Tag("x"),))  # ty: ignore[invalid-argument-type]
    assert alias.extras == (Tag("x"),)

    alias.resolve(INTEGER_ATTRIBUTE)
    assert alias.extras == (Tag("x"),)


def test_nested_annotated_message_names_the_field_and_hints_at_unions_only() -> None:
    with pytest.raises(TypeError) as union:

        class First(State):
            value: Annotated[int, Tag("x")] | None

    assert "Annotated[int | None, ...]" in str(union.value)
    assert "field 'value' of" in "".join(union.value.__notes__)
    assert "First" in "".join(union.value.__notes__)

    with pytest.raises(TypeError) as container:

        class Second(State):
            items: list[Annotated[int, Tag("x")]]

    assert "Annotated[int | None" not in str(container.value)
    assert "move Annotated to the outermost annotation" in str(container.value)
    assert "field 'items' of" in "".join(container.value.__notes__)
    assert "Second" in "".join(container.value.__notes__)


def test_nested_annotated_message_names_the_typeddict_key() -> None:
    class Mapped(TypedDict):
        value: list[Annotated[int, Tag("x")]]

    with pytest.raises(TypeError) as error:

        class Example(State):
            mapped: Mapped

    notes = "".join(error.value.__notes__)
    assert "key 'value' of TypedDict" in notes
    assert "Mapped" in notes


def test_nested_annotated_message_names_the_function_parameter() -> None:
    def foo(value: list[Annotated[int, Tag("x")]]) -> None:
        return None

    with pytest.raises(TypeError) as error:
        Function(foo)

    assert "'value' of function" in "".join(error.value.__notes__)
    assert "foo" in "".join(error.value.__notes__)


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(lambda: Callable[[Annotated[int, Tag("x")]], int], id="parameter"),
        pytest.param(lambda: Callable[[int], Annotated[int, Tag("x")]], id="result"),
        pytest.param(lambda: Callable[..., Annotated[int, Tag("x")]], id="ellipsis"),
        pytest.param(lambda: Callable[[_Alias], int], id="alias"),
        pytest.param(lambda: Callable[[list[Annotated[int, Tag("x")]]], int], id="deep"),
    ],
)
def test_annotated_in_callable_is_rejected(annotation: Callable[[], object]) -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):
        resolved = annotation()

        class Example(State):
            value: resolved  # ty: ignore[invalid-type-form]


class _Callback[T](Protocol):
    def __call__(self, value: T, /) -> int: ...


def test_annotated_in_the_arguments_of_a_callback_protocol_is_rejected() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Example(State):
            value: _Callback[Annotated[int, Tag("x")]]


def test_plain_and_outermost_annotated_callback_protocols_are_allowed() -> None:
    def callback(value: int, /) -> int:
        return value

    class Example(State):
        plain: _Callback[int]
        marked: Annotated[_Callback[int], Tag("callback")]

    assert Example(plain=callback, marked=callback).plain is callback
    assert Example.attribute_annotations("marked") == (Tag("callback"),)


def test_outermost_annotated_callable_is_allowed() -> None:
    class Example(State):
        value: Annotated[Callable[[int], int], Tag("callable")]

    assert Example.attribute_annotations("value") == (Tag("callable"),)


@pytest.mark.parametrize(
    "qualifier",
    [Required, NotRequired, ReadOnly],
)
def test_qualifiers_wrapping_annotated_in_typeddict_keys_are_accepted(
    qualifier: Any,  # noqa: ANN401 - a typing form
) -> None:
    marker = Tag("key")

    class Mapped(TypedDict):
        value: qualifier[Annotated[int, marker]]

    class Example(State):
        mapped: Mapped

    root = Example.__SELF_ATTRIBUTE__
    assert isinstance(root, ObjectAttribute)
    mapped = root.attributes["mapped"]
    assert isinstance(mapped, TypedDictAttribute)
    assert mapped.attributes["value"].extras == (marker,)


def test_alias_nested_then_outermost_is_refused_then_accepted() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Nested(State):
            first: list[_Alias]

    class Outermost(State):
        first: _Alias

    assert Outermost.attribute_annotations("first") == (Tag("alias"),)


def test_alias_outermost_then_nested_is_accepted_then_refused() -> None:
    class Outermost(State):
        first: _Alias

    assert Outermost.attribute_annotations("first") == (Tag("alias"),)

    with pytest.raises(TypeError, match=_OUTERMOST):

        class Nested(State):
            first: list[_Alias]


class _Hostile:
    @override
    def __repr__(self) -> str:
        raise RuntimeError("not renderable")

    __str__ = __repr__


def test_extras_with_a_failing_repr_do_not_break_generic_specialization() -> None:
    class Inner(State):
        value: Annotated[int, _Hostile()]

    class Box[Value](State):
        value: Value

    specialized = Box[Inner]
    assert specialized(value=Inner(value=1)).value == Inner(value=1)
    assert Inner.attribute_annotations("value")[0].__class__ is _Hostile


type _HostileAlias = Annotated[int, _Hostile()]


def test_extras_of_an_alias_with_a_failing_repr_do_not_break_generic_specialization() -> None:
    class Inner(State):
        value: _HostileAlias

    class Box[Value](State):
        value: Value

    assert Box[Inner](value=Inner(value=1)).value == Inner(value=1)


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(lambda: list[Annotated[int, Tag("x")]], id="list"),
        pytest.param(lambda: Annotated[int, Tag("x")] | None, id="union"),
        pytest.param(lambda: Callable[[Annotated[int, Tag("x")]], int], id="callable"),
        pytest.param(lambda: list[_Alias], id="alias"),
    ],
)
def test_nested_annotated_in_plain_function_return_is_rejected(
    annotation: Callable[[], object],
) -> None:
    def foo() -> None: ...

    foo.__annotations__ = {"return": annotation()}

    with pytest.raises(TypeError, match=_OUTERMOST) as error:
        Function(foo)

    notes = "".join(error.value.__notes__)
    assert "'return' of function" in notes
    assert "foo" in notes


def test_plain_function_return_without_annotated_stays_unchecked() -> None:
    def foo() -> list[int]:
        return []

    assert Function(foo)._result_attribute is None  # noqa: SLF001


def test_nested_annotated_message_names_the_type_argument_of_a_generic() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST) as error:
        _Box[Annotated[str, Sensitive()]]

    notes = "".join(error.value.__notes__)
    assert "type argument" in notes
    assert "_Box" in notes


# --- Annotated within the declaration of a type parameter is ignored -------------------


def _plus_hundred(value: int) -> int:
    return value + 100


def _recorded(calls: list[Any], value: object) -> object:
    calls.append(value)
    return value


_DECLARED: tuple[Any, ...] = (
    Validator(_plus_hundred),
    Verifier(_identity),
    Alias("aliased"),
    Description("declared"),
    Tag("declared"),
)

type _DeclaredAlias = Annotated[int, *_DECLARED]
type _DeclaredAliasTwice = Annotated[_DeclaredAlias, Description("outer"), Tag("outer")]


def _bound() -> Any:  # noqa: ANN401 - a class made at runtime
    class Bounded[T: Annotated[int, *_DECLARED]](State):
        x: T

    return Bounded


def _bound_through_alias() -> Any:  # noqa: ANN401 - a class made at runtime
    class Bounded[T: _DeclaredAlias](State):
        x: T

    return Bounded


def _bound_through_alias_twice() -> Any:  # noqa: ANN401 - a class made at runtime
    class Bounded[T: _DeclaredAliasTwice](State):
        x: T

    return Bounded


def _constraints() -> Any:  # noqa: ANN401 - a class made at runtime
    class Constrained[T: (Annotated[int, *_DECLARED], Annotated[str, Tag("string")])](State):
        x: T

    return Constrained


def _constraints_through_alias() -> Any:  # noqa: ANN401 - a class made at runtime
    class Constrained[T: (_DeclaredAlias, str)](State):
        x: T

    return Constrained


def _default() -> Any:  # noqa: ANN401 - a class made at runtime
    class Defaulted[T = Annotated[int, *_DECLARED]](State):
        x: T

    return Defaulted


def _default_through_alias() -> Any:  # noqa: ANN401 - a class made at runtime
    class Defaulted[T = _DeclaredAlias](State):
        x: T

    return Defaulted


_DECLARATIONS = pytest.mark.parametrize(
    "declare",
    [
        pytest.param(_bound, id="bound"),
        pytest.param(_bound_through_alias, id="bound-alias"),
        pytest.param(_bound_through_alias_twice, id="bound-alias-twice"),
        pytest.param(_constraints, id="constraints"),
        pytest.param(_constraints_through_alias, id="constraints-alias"),
        pytest.param(_default, id="default"),
        pytest.param(_default_through_alias, id="default-alias"),
    ],
)


def _assert_ignored(
    cls: Any,  # noqa: ANN401 - a class made at runtime
    value: object = 1,
) -> None:
    attribute: Attribute = _field(cls, "x")
    assert attribute.alias is None
    assert attribute.description is None
    assert cls.attribute_annotations("x") == ()
    assert cls(x=value).x == value
    schema = cls.json_schema()
    assert "declared" not in schema
    assert "aliased" not in schema


@_DECLARATIONS
def test_annotated_in_type_parameter_declaration_is_ignored(declare: Callable[[], Any]) -> None:
    _assert_ignored(declare())


@_DECLARATIONS
def test_annotated_in_type_parameter_declaration_is_ignored_when_specialized(
    declare: Callable[[], Any],
) -> None:
    _assert_ignored(declare()[int])


def test_annotated_in_bound_is_checked_as_the_bare_type() -> None:
    class Bounded[T: Annotated[int, Validator(_plus_hundred)]](State):
        x: T

    assert Bounded[int](x=1).x == 1
    with pytest.raises(TypeError, match="bound"):
        Bounded[str]  # ty: ignore[invalid-type-arguments]


def test_annotated_in_constraints_is_checked_as_the_bare_types() -> None:
    class Constrained[T: (Annotated[int, Tag("a")], Annotated[str, Tag("b")])](State):
        x: T

    assert Constrained[str](x="a").x == "a"
    assert Constrained(x="a").x == "a"
    with pytest.raises(TypeError, match="constrained"):
        Constrained[float]  # ty: ignore[invalid-type-arguments]


def test_annotated_in_default_fills_a_partial_specialization() -> None:
    class Pair[T, U = Annotated[int, Validator(_plus_hundred), Alias("u")]](State):
        t: T
        u: U

    specialized = Pair[str]
    assert specialized(t="a", u=1).u == 1
    assert _field(specialized, "u").alias is None
    assert specialized.attribute_annotations("u") == ()


def test_annotated_in_declaration_does_not_leak_into_annotated_fields() -> None:
    marker = Tag("field")

    class Bounded[T: Annotated[int, Tag("declared")]](State):
        x: Annotated[T, marker]

    assert Bounded.attribute_annotations("x") == (marker,)
    assert Bounded[int].attribute_annotations("x") == (marker,)


def test_annotated_in_declaration_of_a_function_parameter_is_ignored() -> None:
    def foo[T: Annotated[int, Validator(_plus_hundred), Alias("aliased")]](value: T) -> int:
        return 0

    assert Function(foo).attribute_annotations("value") == ()
    (validated,), _ = Function(foo).validate_arguments(1)
    assert validated == 1


def test_nested_annotated_in_a_declaration_is_still_refused() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Bounded[T: list[Annotated[int, Tag("nested")]]](State):
            x: T


type _GenericAnnotated[T] = Annotated[T, Validator(_plus_hundred), Tag("generic")]
type _GenericAnnotatedChained[T] = _GenericAnnotated[T]


def test_generic_alias_of_annotated_is_applied_to_a_type_parameter() -> None:
    class Holder[T](State):
        x: _GenericAnnotated[T]

    assert Holder.attribute_annotations("x") == (Tag("generic"),)
    assert Holder(x=1).x == 101

    specialized = Holder[int]
    assert specialized.attribute_annotations("x") == (Tag("generic"),)
    assert specialized(x=1).x == 101
    with pytest.raises(ValidationError):
        specialized(x="a")  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_chained_through_another_alias() -> None:
    class Holder[T](State):
        x: _GenericAnnotatedChained[T]

    assert Holder[int].attribute_annotations("x") == (Tag("generic"),)
    assert Holder[int](x=1).x == 101


def test_generic_alias_of_annotated_is_applied_to_a_concrete_type() -> None:
    class Holder(State):
        x: _GenericAnnotated[int]

    assert Holder.attribute_annotations("x") == (Tag("generic"),)
    assert Holder(x=1).x == 101
    with pytest.raises(ValidationError):
        Holder(x="a")  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_agrees_with_is_annotated() -> None:
    assert is_annotated(_GenericAnnotated[int])
    assert is_annotated(_GenericAnnotatedChained[int])
    assert not is_annotated(list[int])


def test_generic_alias_of_annotated_nested_is_rejected() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Holder[T](State):
            x: list[_GenericAnnotated[T]]


def test_generic_alias_of_annotated_nested_with_a_concrete_type_is_refused() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Holder(State):
            x: list[_GenericAnnotated[int]]


def test_generic_alias_of_annotated_as_a_type_argument_is_refused() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Holder(State):
            x: _Box[_GenericAnnotated[int]]


type _Reordered[K, V] = Annotated[dict[V, K], Tag("reordered")]
type _Unused[T, U] = Annotated[T, Tag("unused")]
type _Defaulted[T, U = str] = Annotated[dict[T, U], Tag("defaulted")]
type _Variadic[*Ts] = Annotated[tuple[*Ts], Tag("variadic")]
type _Leading[T, *Ts] = Annotated[tuple[*Ts, T], Tag("leading")]
type _Bare[T] = Annotated[T, Tag("bare")]
type _BareBound[T: int] = Annotated[T, Tag("bound")]
type _BareConstrained[T: (int, str)] = Annotated[T, Tag("constrained")]
type _BareDefault[T = int] = Annotated[T, Tag("default")]
type _BarePair[T, U = str] = Annotated[dict[T, U], Tag("pair")]
type _BareVariadic[*Ts] = Annotated[tuple[*Ts], Tag("bare-variadic")]
type _BareSignature[**P] = Annotated[Callable[P, int], Tag("bare-signature")]
type _BareVariadicDefault[*Ts = *tuple[int, str]] = Annotated[
    tuple[*Ts], Tag("bare-variadic-default")
]


def test_generic_alias_of_annotated_binds_arguments_by_its_own_parameters() -> None:
    class Holder(State):
        x: _Reordered[int, str]

    assert Holder.attribute_annotations("x") == (Tag("reordered"),)
    assert Holder(x={"a": 1}).x == {"a": 1}
    with pytest.raises(ValidationError):
        Holder(x={1: "a"})  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_ignores_an_unused_parameter() -> None:
    class Holder(State):
        x: _Unused[int, str]

    assert Holder.attribute_annotations("x") == (Tag("unused"),)
    assert Holder(x=1).x == 1
    with pytest.raises(ValidationError):
        Holder(x="a")  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_fills_a_defaulted_parameter() -> None:
    class Holder(State):
        x: _Defaulted[int]

    assert Holder.attribute_annotations("x") == (Tag("defaulted"),)
    assert Holder(x={1: "a"}).x == {1: "a"}
    with pytest.raises(ValidationError):
        Holder(x={1: 1})  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_splices_a_variadic_parameter() -> None:
    class Holder(State):
        x: _Variadic[int, str]
        y: _Leading[int, str, bool]

    assert Holder(x=(1, "a"), y=("a", True, 1)).y == ("a", True, 1)
    with pytest.raises(ValidationError):
        Holder(x=(1, "a"), y=(1, "a", True))  # ty: ignore[invalid-argument-type]

    with pytest.raises(ValidationError):
        Holder(x=("a", 1), y=("a", True, 1))  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_rejects_a_wrong_number_of_arguments() -> None:
    with pytest.raises(TypeError, match="takes 2 type arguments"):

        class Holder(State):
            x: _Unused[int]  # ty: ignore[invalid-type-arguments]


def test_generic_alias_of_annotated_with_a_class_parameter_binds_by_its_own_parameters() -> None:
    class Holder[A, B](State):
        x: _Reordered[A, B]

    specialized = Holder[int, str]
    assert specialized(x={"a": 1}).x == {"a": 1}
    with pytest.raises(ValidationError):
        specialized(x={1: "a"})  # ty: ignore[invalid-argument-type]


def test_bare_generic_alias_of_annotated_stands_for_what_it_is_not_given() -> None:
    class Holder(State):
        free: _Bare
        bound: _BareBound
        constrained: _BareConstrained
        default: _BareDefault
        pair: _BarePair

    assert Holder.attribute_annotations("default") == (Tag("default"),)
    assert Holder.attribute_annotations("pair") == (Tag("pair"),)
    holder = Holder(free="a", bound=1, constrained="a", default=1, pair={"k": "v"})
    assert holder.free == "a"
    with pytest.raises(ValidationError):
        Holder(free="a", bound="a", constrained="a", default=1, pair={})
    with pytest.raises(ValidationError):
        Holder(free="a", bound=1, constrained="a", default="a", pair={})  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        Holder(free="a", bound=1, constrained="a", default=1, pair={"k": 1})  # ty: ignore[invalid-argument-type]


def test_bare_generic_alias_of_annotated_is_not_taken_for_a_class_parameter_of_its_name() -> None:
    class Holder[T](State):
        x: _BareDefault
        y: T

    specialized = Holder[str]
    assert specialized(x=1, y="a").x == 1
    with pytest.raises(ValidationError):
        specialized(x="a", y="a")  # ty: ignore[invalid-argument-type]


def test_bare_generic_alias_of_annotated_with_variadic_and_signature_parameters() -> None:
    class Holder(State):
        variadic: _BareVariadic
        signature: _BareSignature

    # any tuple and any call, as an unspecialized generic class stands for
    holder: Any = Holder
    assert holder(variadic=(), signature=lambda: 1).variadic == ()
    assert holder(variadic=(1, "a"), signature=abs).variadic == (1, "a")
    with pytest.raises(ValidationError):
        holder(variadic=1, signature=lambda: 1)


def _bound_by_bare_variadic() -> Any:  # noqa: ANN401 - a class made at runtime
    class Holder[T: _BareVariadic](State):
        value: T

    return Holder


def _bound_by_bare_variadic_with_default() -> Any:  # noqa: ANN401 - a class made at runtime
    class Holder[T: _BareVariadicDefault](State):
        value: T

    return Holder


def _field_of_bare_variadic_with_default() -> Any:  # noqa: ANN401 - a class made at runtime
    class Holder(State):
        value: _BareVariadicDefault

    return Holder


@pytest.mark.parametrize(
    ("declare", "accepted", "refused"),
    [
        pytest.param(
            _bound_by_bare_variadic,
            [(), (1, "a")],
            [1, "a"],
            id="bound",
        ),
        pytest.param(
            _bound_by_bare_variadic_with_default,
            [(1, "a")],
            [(), ("a", 1), (1, "a", 2)],
            id="bound-with-default",
        ),
        pytest.param(
            _field_of_bare_variadic_with_default,
            [(1, "a")],
            [(), ("a", 1), (1, "a", 2)],
            id="field-with-default",
        ),
    ],
)
def test_bare_variadic_generic_alias_of_annotated_stands_for_the_same_tuple_everywhere(
    declare: Callable[[], Any],
    accepted: Sequence[Any],
    refused: Sequence[Any],
) -> None:
    holder: Any = declare()

    for value in accepted:
        assert holder(value=value).value == value
    for value in refused:
        with pytest.raises(ValidationError):
            holder(value=value)


def test_generic_alias_of_annotated_as_the_return_of_a_function() -> None:
    def bare() -> _Bare: ...

    def specialized() -> _GenericAnnotated[int]:
        return 1

    assert Function(bare).attribute_annotations("return") == (Tag("bare"),)
    assert Function(specialized)() == 101


def test_generic_alias_of_annotated_as_a_function_parameter() -> None:
    def foo(value: _Reordered[int, str], other: _Bare) -> Any:  # noqa: ANN401 - the signature under test
        return value

    assert Function(foo).attribute_annotations("value") == (Tag("reordered"),)
    assert Function(foo).attribute_annotations("other") == (Tag("bare"),)
    assert Function(foo)({"a": 1}, 1) == {"a": 1}
    with pytest.raises(ValidationError):
        Function(foo)({1: "a"}, 1)  # ty: ignore[invalid-argument-type]


def test_generic_alias_of_annotated_in_a_declaration_is_ignored_as_a_direct_one_is() -> None:
    class Bounded[T: _GenericAnnotated[int]](State):
        x: T

    class Constrained[T: (_GenericAnnotated[int], _GenericAnnotated[str])](State):
        x: T

    class Defaulted[T = _GenericAnnotated[int]](State):
        x: T

    class BareBound[T: _Bare](State):
        x: T

    for cls in (Bounded, Constrained, Defaulted, BareBound):
        _assert_ignored(cls)
        _assert_ignored(cls[int])

    assert Defaulted(x=1).x == 1
    with pytest.raises(ValidationError):
        Defaulted(x="a")


def test_generic_alias_of_annotated_in_a_declaration_binds_by_its_own_parameters() -> None:
    class Bounded[T: _Reordered[int, str]](State):
        x: T

    class Defaulted[T = _Reordered[int, str]](State):
        x: T

    for cls in (Bounded, Defaulted):
        assert cls(x={"a": 1}).x == {"a": 1}
        with pytest.raises(ValidationError):
            cls(x={1: "a"})  # ty: ignore[invalid-argument-type]


def test_qualifiers_wrapping_a_forward_reference_are_peeled_as_any_other() -> None:
    class Keys(TypedDict):
        name: Required[str]
        note: NotRequired[Annotated[str, Tag("note")]]

    class Holder(State):
        fixed: Final[Annotated[int, Tag("fixed")]]
        keys: Keys

    assert Holder.attribute_annotations("fixed") == (Tag("fixed"),)
    assert Holder(fixed=1, keys={"name": "n"}).keys == {"name": "n"}
    assert Holder(fixed=1, keys={"name": "n", "note": "x"}).keys["note"] == "x"


def test_generic_alias_of_annotated_given_a_variadic_class_parameter() -> None:
    class Holder[*Ts](State):
        x: _Variadic[*Ts]

    specialized = Holder[int, str]
    assert specialized(x=(1, "a")).x == (1, "a")
    with pytest.raises(ValidationError):
        specialized(x=("a", 1))  # ty: ignore[invalid-argument-type]


type _FinalAlias = Final[int]  # ty: ignore[invalid-type-form]
type _FinalAliasChained = _FinalAlias
type _FinalBare[T] = Final[T]  # ty: ignore[invalid-type-form]
type _RequiredAlias = Required[int]  # ty: ignore[invalid-type-form]
type _NotRequiredAlias = NotRequired[int]  # ty: ignore[invalid-type-form]
type _FinalAnnotatedAlias = Final[Annotated[int, Tag("final")]]  # ty: ignore[invalid-type-form]


def test_type_alias_of_a_qualifier_is_peeled_as_the_whole_annotation() -> None:
    class Keys(TypedDict):
        required: _RequiredAlias
        optional: _NotRequiredAlias

    class Holder(State):
        fixed: _FinalAlias
        chained: _FinalAliasChained
        bare: _FinalBare
        required: _RequiredAlias
        annotated: _FinalAnnotatedAlias
        keys: Keys

    assert Holder.attribute_annotations("annotated") == (Tag("final"),)
    holder = Holder(fixed=1, chained=2, bare="a", required=3, annotated=4, keys={"required": 1})  # ty: ignore[invalid-argument-type]
    assert holder.chained == 2
    with pytest.raises(ValidationError):
        Holder(fixed="a", chained=2, bare="a", required=3, annotated=4, keys={"required": 1})  # ty: ignore[invalid-argument-type]


def test_type_alias_of_not_required_is_refused_for_a_state_attribute() -> None:
    with pytest.raises(TypeError, match="NotRequired"):

        class Holder(State):
            x: _NotRequiredAlias


def test_generic_alias_of_annotated_with_a_wrong_number_of_arguments_is_refused_always() -> None:
    type NoParameters[T, U] = Annotated[int, Tag("none")]

    with pytest.raises(TypeError, match="takes 2 type arguments"):

        class Holder(State):
            x: NoParameters[int]  # ty: ignore[invalid-type-arguments]


type _DefaultedSignature[**P = [int]] = Annotated[Callable[P, int], Tag("defaulted-signature")]


def test_bare_generic_alias_of_annotated_uses_the_default_of_a_signature_parameter() -> None:
    def one(x: int) -> int:
        return x

    def none() -> int:
        return 1

    class Holder(State):
        bare: _DefaultedSignature
        empty: _DefaultedSignature[[]]

    assert Holder(bare=one, empty=none).bare is one
    with pytest.raises(ValidationError):
        Holder(bare=none, empty=none)  # ty: ignore[invalid-argument-type]

    with pytest.raises(ValidationError):
        Holder(bare=one, empty=one)  # ty: ignore[invalid-argument-type]


def test_deferred_qualifier_alias_is_resolved_as_a_whole_annotation() -> None:
    class Holder(State):
        fixed: _FinalAlias
        annotated: _FinalAnnotatedAlias

    assert Holder(fixed=1, annotated=2).fixed == 1
    assert Holder.attribute_annotations("annotated") == (Tag("final"),)
    with pytest.raises(ValidationError):
        Holder(fixed="a", annotated=2)  # ty: ignore[invalid-argument-type]


class _PartialKeys(TypedDict, total=False):
    required: _RequiredAlias
    optional: int


def test_alias_of_required_keeps_a_key_required_in_a_partial_typeddict() -> None:
    class Holder(State):
        keys: _PartialKeys

    assert Holder(keys={"required": 1}).keys == {"required": 1}
    with pytest.raises(ValidationError):
        Holder(keys={})
    with pytest.raises(ValidationError):
        Holder(keys={"optional": 1})


def test_annotated_in_the_explicit_arguments_of_a_generic_alias_is_refused() -> None:
    with pytest.raises(TypeError, match=_OUTERMOST):

        class Holder(State):
            x: _GenericAnnotated[_Alias]


def test_generic_alias_wrapped_by_an_outer_annotated_stays_valid() -> None:
    class Holder(State):
        x: Annotated[_GenericAnnotated[int], Tag("outer")]

    assert Tag("generic") in Holder.attribute_annotations("x")
    assert Tag("outer") in Holder.attribute_annotations("x")
