from dataclasses import dataclass
from typing import Annotated

import pytest

import haiway
import haiway.attributes
import haiway.types
from haiway import Alias, Description, Function, State

# --- exports ------------------------------------------------------------------------


def test_attribute_annotations_is_not_a_free_function() -> None:
    assert "attribute_annotations" not in haiway.__all__
    assert not hasattr(haiway, "attribute_annotations")
    assert "attribute_annotations" not in haiway.attributes.__all__
    assert callable(State.attribute_annotations)


@pytest.mark.parametrize(
    "name",
    ("Attribute", "TextRedaction", "KeysRedaction", "Redaction", "Redacted"),
)
def test_internal_names_are_not_exported_from_haiway(name: str) -> None:
    assert name not in haiway.__all__
    assert not hasattr(haiway, name)
    assert name not in haiway.types.__all__


@pytest.mark.parametrize("name", ("TextRedaction", "KeysRedaction", "Redaction"))
def test_redactions_are_not_exported_from_attributes(name: str) -> None:
    assert name not in haiway.attributes.__all__


def test_state_has_no_attributes_property() -> None:
    assert not hasattr(State, "__ATTRIBUTES__")


def test_function_has_no_arguments_or_result_members() -> None:
    def foo(value: int) -> int:
        return value

    assert not hasattr(Function(foo), "arguments")
    assert not hasattr(Function(foo), "result")


# --- markers -------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    title: str


@dataclass(frozen=True)
class Unit:
    symbol: str


class Flag:
    pass


class Base(State):
    def describe(self) -> str:
        return type(self).__name__


class Table(Base):
    identifier: Annotated[int, Column("id"), Alias("ident")]
    name: Annotated[str, Column("Name"), Unit("-"), Description("the name")]
    weight: Annotated[float, Unit("kg"), Column("Weight")] = 0.0
    flagged: Annotated[bool, Flag] = False
    plain: str = ""
    nickname: Annotated[str | None, Column("Nick")] = None


# --- State fields ----------------------------------------------------------------------


def test_attribute_annotations_of_a_state_field() -> None:
    assert Table.attribute_annotations("name") == (Column("Name"), Unit("-"))
    assert Table.attribute_annotations("weight") == (Unit("kg"), Column("Weight"))
    assert Table.attribute_annotations("flagged") == (Flag,)
    assert Table.attribute_annotations("plain") == ()


def test_attribute_annotations_filter_by_kind() -> None:
    assert Table.attribute_annotations("name", Column) == (Column("Name"),)
    assert Table.attribute_annotations("name", Unit) == (Unit("-"),)
    assert Table.attribute_annotations("name", Flag) == ()
    assert Table.attribute_annotations("plain", Column) == ()


def test_attribute_annotations_keep_declaration_order_with_alias_items_first() -> None:
    type Tagged = Annotated[int, Column("inner")]

    class Example(State):
        value: Annotated[Tagged, Unit("outer"), Column("after")]

    assert Example.attribute_annotations("value") == (
        Column("inner"),
        Unit("outer"),
        Column("after"),
    )
    assert Example.attribute_annotations("value", Column) == (Column("inner"), Column("after"))


def test_attribute_annotations_of_an_aliased_field_use_the_declared_name() -> None:
    assert Table.attribute_annotations("identifier") == (Column("id"),)
    with pytest.raises(KeyError, match="ident"):
        Table.attribute_annotations("ident")


def test_attribute_annotations_of_an_optional_field() -> None:
    assert Table.attribute_annotations("nickname") == (Column("Nick"),)


def test_attribute_annotations_of_an_unknown_name_raise_key_error() -> None:
    with pytest.raises(KeyError, match="missing"):
        Table.attribute_annotations("missing")


def test_attribute_annotations_of_a_state_without_fields_raise_key_error() -> None:
    with pytest.raises(KeyError, match="anything"):
        Base.attribute_annotations("anything")


def test_attribute_annotations_are_available_through_an_attribute_less_base() -> None:
    assert issubclass(Table, Base)
    assert Table.attribute_annotations("name", Column) == (Column("Name"),)


def test_library_collects_columns_from_the_fields() -> None:
    columns = {
        field.name: Table.attribute_annotations(field.name, Column)[0].title
        for field in Table.__FIELDS__
        if Table.attribute_annotations(field.name, Column)
    }

    assert columns == {
        "identifier": "id",
        "name": "Name",
        "weight": "Weight",
        "nickname": "Nick",
    }


def test_field_named_attribute_annotations_is_refused() -> None:
    with pytest.raises(TypeError, match="attribute_annotations"):

        class Example(State):
            attribute_annotations: Annotated[int, Unit("n")]  # ty: ignore[incompatible-attribute-override]


class Customer(State):
    email: Annotated[str, Column("Email")]
    plain: str = ""


class Order(State):
    customer: Annotated[Customer, Unit("c")]


def test_nested_fields_are_read_on_their_own_class() -> None:
    assert Order.attribute_annotations("customer") == (Unit("c"),)
    assert Customer.attribute_annotations("email") == (Column("Email"),)
    with pytest.raises(KeyError, match="email"):
        Order.attribute_annotations("email")


# --- generics ------------------------------------------------------------------------


class Box[Value](State):
    value: Annotated[Value, Column("boxed")]
    label: Annotated[str, Unit("text")] = ""


def test_attribute_annotations_of_a_specialized_state() -> None:
    assert Box[int].attribute_annotations("value") == (Column("boxed"),)
    assert Box[int].attribute_annotations("label", Unit) == (Unit("text"),)
    assert Box.attribute_annotations("value") == (Column("boxed"),)


# --- Function ------------------------------------------------------------------------


def _signature_example(
    first: Annotated[int, Column("first")],
    /,
    second: Annotated[str, Column("second"), Unit("s")],
    *rest: Annotated[int, Column("rest")],
    flag: Annotated[bool, Flag] = False,
    **options: Annotated[str, Column("options")],
) -> Annotated[int, Column("result"), Unit("r")]:
    return 0


@pytest.mark.parametrize(
    ("name", "expected"),
    (
        ("first", (Column("first"),)),
        ("second", (Column("second"), Unit("s"))),
        ("rest", (Column("rest"),)),
        ("flag", (Flag,)),
        ("options", (Column("options"),)),
        ("return", (Column("result"), Unit("r"))),
    ),
)
def test_function_annotations_by_name(name: str, expected: tuple[object, ...]) -> None:
    assert Function(_signature_example).attribute_annotations(name) == expected


def test_function_annotations_filter_by_kind() -> None:
    function = Function(_signature_example)

    assert function.attribute_annotations("second", Unit) == (Unit("s"),)
    assert function.attribute_annotations("second", Flag) == ()
    assert function.attribute_annotations("return", Column) == (Column("result"),)


def test_function_annotations_of_a_plain_return_and_parameter_are_empty() -> None:
    def plain(value: int) -> int:
        return value

    function = Function(plain)

    assert function.attribute_annotations("value") == ()
    assert function.attribute_annotations("return") == ()
    assert function.attribute_annotations("return", Column) == ()


def test_function_annotations_of_an_aliased_parameter_use_the_declared_name() -> None:
    def aliased(value: Annotated[int, Alias("renamed"), Unit("v")]) -> int:
        return value

    assert Function(aliased).attribute_annotations("value") == (Unit("v"),)
    with pytest.raises(KeyError):
        Function(aliased).attribute_annotations("renamed")


def test_function_annotations_of_an_unknown_name_raise_key_error() -> None:
    with pytest.raises(KeyError, match="missing"):
        Function(_signature_example).attribute_annotations("missing")


def test_library_reads_markers_from_function_parameters() -> None:
    def compute(
        width: Annotated[int, Unit("m"), Description("width")],
        height: Annotated[int, Unit("m")],
        scale: int = 1,
    ) -> Annotated[int, Unit("m2"), Column("area")]:
        return width * height * scale

    function = Function(compute)

    assert function.attribute_annotations("width", Unit) == (Unit("m"),)
    assert function.attribute_annotations("height", Unit) == (Unit("m"),)
    assert function.attribute_annotations("scale") == ()
    assert function.attribute_annotations("return", Unit) == (Unit("m2"),)
    assert function.attribute_annotations("return", Column) == (Column("area"),)
