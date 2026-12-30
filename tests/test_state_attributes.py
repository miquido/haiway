import datetime
import enum
import pathlib
import sys
import typing
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated, Any, Final, NotRequired, ReadOnly, Required, TypedDict

import pytest
import typing_extensions as te

from haiway import State
from haiway.attributes import annotations as annotations_module
from haiway.attributes import native
from haiway.attributes.annotations import (
    AliasAttribute,
    AttributeAnnotation,
    DatetimeAttribute,
    IntegerAttribute,
    MetaAttribute,
    NoneAttribute,
    ObjectAttribute,
    PathAttribute,
    StrEnumAttribute,
    TimeAttribute,
    TimedeltaAttribute,
    TupleAttribute,
    TypedDictAttribute,
    UUIDAttribute,
    ValidableAttribute,
)
from haiway.attributes.validation import ValidationError, Validator
from haiway.types import Alias, Description, Meta, Specification
from tests.specifications import entries_at, node_at

_SENTINEL = object()


def _validate(annotation: AttributeAnnotation, value: object) -> object:
    return native.validate(native.compile(annotation), value)


def ensure_positive(value: int) -> int:
    if value <= 0:
        raise ValueError("expected positive value")

    return value


@contextmanager
def register_type(name: str, obj: object) -> Generator[None]:
    previous = globals().get(name, _SENTINEL)
    globals()[name] = obj
    try:
        yield
    finally:
        if previous is _SENTINEL:
            globals().pop(name, None)
        else:
            globals()[name] = previous


def attribute_of(cls: type[State], name: str) -> AttributeAnnotation:
    self_attribute = getattr(cls, "__SELF_ATTRIBUTE__", None)
    assert isinstance(self_attribute, ObjectAttribute)
    return self_attribute.attributes[name]


def test_alias_attribute_annotations_returns_empty_before_resolution() -> None:
    alias = AliasAttribute(
        type_alias="Example",
        module="tests.test_state_attributes",
    )

    assert alias.annotations == ()


def test_type_none_attribute_resolves_to_none_attribute() -> None:
    class Example(State):
        explicit_none: None

    annotation = attribute_of(Example, "explicit_none")

    assert isinstance(annotation, NoneAttribute)
    assert annotation.base is None
    assert _validate(annotation, None) is None
    with pytest.raises(TypeError):
        _validate(annotation, "not-none")


def test_attribute_annotations_handle_string_metadata_as_description() -> None:
    class Example(State):
        value: Annotated[Annotated[int, "inner"], "outer"]

    annotation = attribute_of(Example, "value")
    assert isinstance(annotation, IntegerAttribute)
    assert annotation.alias is None
    assert annotation.description == "outer"
    assert annotation.specification is None
    assert annotation.required is True


def test_attribute_annotations_skip_final_wrapper() -> None:
    class Example(State):
        value: Final[int]

    annotation = attribute_of(Example, "value")
    assert isinstance(annotation, IntegerAttribute)
    assert annotation.alias is None
    assert annotation.description is None
    assert annotation.specification is None
    assert annotation.required is True


def test_attribute_annotations_attach_validator_metadata() -> None:
    class Example(State):
        value: Annotated[int, Validator(ensure_positive)]

    annotation = attribute_of(Example, "value")
    assert isinstance(annotation, ValidableAttribute)
    assert _validate(annotation, 5) == 5
    with pytest.raises(ValueError):
        _validate(annotation, 0)


class PositiveInt(int):
    @classmethod
    def validate(cls, value: int) -> PositiveInt:
        candidate = cls(value)
        if candidate <= 0:
            raise ValueError("expected positive value")

        return candidate


def ensure_less_than_ten(value: PositiveInt) -> PositiveInt:
    if value >= 10:
        raise ValueError("expected value lower than ten")

    return value


class Example(State):
    value: Annotated[PositiveInt, Validator(ensure_less_than_ten)]


def test_attribute_annotations_stack_validators() -> None:
    annotation = attribute_of(Example, "value")
    assert isinstance(annotation, ValidableAttribute)
    validated_value = PositiveInt.validate(5)
    assert _validate(annotation, validated_value) == validated_value

    with pytest.raises(ValueError):
        _validate(annotation, -1)

    with pytest.raises(ValueError):
        _validate(annotation, PositiveInt(10))


def test_attribute_annotations_include_alias_description_specification() -> None:
    class Example(State):
        value: Annotated[
            str,
            Alias("example"),
            Description("Example value"),
            Specification({"type": "string"}),
        ]

    annotation = attribute_of(Example, "value")
    assert annotation.alias == "example"
    assert annotation.description == "Example value"
    assert annotation.specification == {"type": "string"}


def test_state_specification_uses_alias_and_description_metadata() -> None:
    class Example(State):
        value: Annotated[str, Alias("external_name"), Description("External name description")]

    specification = Example.__SPECIFICATION__
    assert specification is not None

    properties = entries_at(specification, "properties")
    assert "external_name" in properties
    assert properties["external_name"]["description"] == "External name description"


def test_state_specification_marks_required_fields() -> None:
    class Example(State):
        required_value: str
        alias_required: Annotated[int, Alias("external")]
        optional_default: int = 1

    specification = Example.__SPECIFICATION__
    assert specification is not None
    assert node_at(specification, "required") == ["required_value", "external"]


def test_state_specification_missing_when_child_has_no_specification() -> None:
    class Example(State):
        callback: typing.Callable[[int], int]

    assert Example.__SERIALIZABLE__ is False
    with pytest.raises(TypeError, match="cannot be represented using json schema"):
        _ = Example.__SPECIFICATION__


def test_state_specification_manual_override_for_unspecified_type() -> None:
    class Example(State):
        callback: Annotated[typing.Callable[[int], int], Specification({"type": "string"})]

    specification = Example.__SPECIFICATION__
    assert specification is not None
    assert node_at(specification, "properties", "callback") == {"type": "string"}


def test_meta_attribute_resolution_and_specification() -> None:
    class Example(State):
        meta: Meta

    annotation = attribute_of(Example, "meta")
    assert isinstance(annotation, MetaAttribute)
    meta_value = Meta.of({"name": "example"})
    assert _validate(annotation, meta_value) is meta_value
    validated = _validate(annotation, {"kind": "example"})
    assert isinstance(validated, Meta)

    specification = Example.__SPECIFICATION__
    assert specification is not None
    assert node_at(specification, "properties", "meta") == {
        "type": "object",
        "additionalProperties": True,
    }


def test_typed_dict_annotations_converts() -> None:
    class ExampleMapping(TypedDict):
        annotated: Annotated[int, "meta"]
        required_value: Required[int]
        optional_value: NotRequired[int]

    with register_type("ExampleMapping", ExampleMapping):

        class Example(State):
            mapping: ExampleMapping

    annotation = attribute_of(Example, "mapping")
    assert isinstance(annotation, TypedDictAttribute)

    attributes = annotation.attributes
    annotated_attribute = attributes["annotated"]
    assert isinstance(annotated_attribute, IntegerAttribute)
    assert annotated_attribute.alias is None
    assert annotated_attribute.description == "meta"
    assert annotated_attribute.specification is None
    assert annotated_attribute.required is True

    required_attribute = attributes["required_value"]
    assert isinstance(required_attribute, IntegerAttribute)
    assert required_attribute.required is True

    optional_attribute = attributes["optional_value"]
    assert isinstance(optional_attribute, IntegerAttribute)
    assert optional_attribute.required is False


def test_typed_dict_required_preserves_inner_annotations() -> None:
    class ExampleMapping(TypedDict):
        required_value: Required[Annotated[int, "inner"]]
        required: Required[Annotated[int, Description("required")]]

    with register_type("ExampleMapping", ExampleMapping):

        class Example(State):
            mapping: ExampleMapping

    annotation = attribute_of(Example, "mapping")
    assert isinstance(annotation, TypedDictAttribute)
    required_value = annotation.attributes["required_value"]
    assert isinstance(required_value, IntegerAttribute)
    assert required_value.alias is None
    assert required_value.description == "inner"
    assert required_value.specification is None

    required_attribute = annotation.attributes["required"]
    assert isinstance(required_attribute, IntegerAttribute)
    assert required_attribute.description == "required"


def test_typed_dict_not_required_metadata_from_typing_extensions() -> None:
    class MappingExt(TypedDict):
        flag: te.NotRequired[bool]

    with register_type("MappingExt", MappingExt):

        class Example(State):
            mapping: MappingExt

    annotation = attribute_of(Example, "mapping")
    assert isinstance(annotation, TypedDictAttribute)
    flag_annotation = annotation.attributes["flag"]
    assert flag_annotation.required is False


def test_private_annotations_are_exposed() -> None:
    class Example(State):
        value: int
        _cache: dict[str, str]

    self_attribute = Example.__SELF_ATTRIBUTE__
    assert "value" in self_attribute.attributes
    assert "_cache" in self_attribute.attributes
    assert "_cache" in getattr(Example, "__slots__", ())


def test_generic_alias_preserves_specialized_base() -> None:
    class Box[T](State):
        item: T

    with register_type("Box", Box):

        class Container(State):
            box: Box[int]

    annotation = attribute_of(Container, "box")
    assert isinstance(annotation, ObjectAttribute)
    assert annotation.base is Box[int]


def test_generic_alias_records_type_parameters_on_specialization() -> None:
    class Box[T](State):
        item: T

    with register_type("Box", Box):
        specialized_box = Box[int]
    assert specialized_box.__TYPE_PARAMETERS__ == {"T": int}


def test_generic_alias_nested_specialization_propagates() -> None:
    class Box[T](State):
        item: T

    with register_type("Box", Box):

        class Wrapper[T](State):
            box: Box[T]

        with register_type("Wrapper", Wrapper):
            annotation = attribute_of(Wrapper[int], "box")
    assert annotation.base is Box[int]


def test_uuid_attribute_accepts_string_representation() -> None:
    class Example(State):
        identifier: uuid.UUID

    annotation = attribute_of(Example, "identifier")
    assert isinstance(annotation, UUIDAttribute)
    generated = uuid.uuid4()
    assert _validate(annotation, generated) is generated
    assert _validate(annotation, str(generated)) == generated
    with pytest.raises(ValueError):
        _validate(annotation, "not-a-uuid")


def test_datetime_attribute_parses_iso_strings() -> None:
    class Example(State):
        created_at: datetime.datetime

    annotation = attribute_of(Example, "created_at")
    assert isinstance(annotation, DatetimeAttribute)
    iso_value = "2024-05-06T07:08:09"
    parsed = _validate(annotation, iso_value)
    assert parsed == datetime.datetime.fromisoformat(iso_value)
    with pytest.raises(TypeError):
        _validate(annotation, 123)


def test_time_attribute_parses_iso_strings() -> None:
    class Example(State):
        scheduled_at: datetime.time

    annotation = attribute_of(Example, "scheduled_at")
    assert isinstance(annotation, TimeAttribute)
    iso_value = "07:08:09"
    parsed = _validate(annotation, iso_value)
    assert parsed == datetime.time.fromisoformat(iso_value)
    with pytest.raises(TypeError):
        _validate(annotation, 123)


def test_tuple_attribute_requires_fixed_length() -> None:
    class Example(State):
        payload: tuple[int, str]

    annotation = attribute_of(Example, "payload")
    assert isinstance(annotation, TupleAttribute)
    result = _validate(annotation, [1, "ok"])
    assert result == (1, "ok")

    with pytest.raises(ValueError, match="expected tuple length 2"):
        _validate(annotation, [1])


def test_timedelta_attribute_accepts_timedelta_and_iso_duration() -> None:
    class Example(State):
        timeout: datetime.timedelta

    annotation = attribute_of(Example, "timeout")
    assert isinstance(annotation, TimedeltaAttribute)
    valid = _validate(annotation, datetime.timedelta(seconds=5))
    assert valid == datetime.timedelta(seconds=5)
    assert _validate(annotation, "PT5S") == datetime.timedelta(seconds=5)
    with pytest.raises(TypeError):
        _validate(annotation, 1.5)
    with pytest.raises(ValueError):
        _validate(annotation, "5 seconds")


def test_path_attribute_accepts_path_like_values() -> None:
    class Example(State):
        location: pathlib.Path

    annotation = attribute_of(Example, "location")
    assert isinstance(annotation, PathAttribute)
    resolved = _validate(annotation, "data/file.txt")
    assert resolved == pathlib.Path("data/file.txt")
    assert isinstance(resolved, pathlib.Path)


def test_str_enum_attribute_accepts_value_and_name() -> None:
    class Color(enum.StrEnum):
        RED = "red"
        BLUE = "blue"

    with register_type("Color", Color):

        class Example(State):
            color: Color

    annotation = attribute_of(Example, "color")
    assert isinstance(annotation, StrEnumAttribute)
    assert _validate(annotation, "red") is Color.RED
    assert _validate(annotation, "RED") is Color.RED
    with pytest.raises(ValueError):
        _validate(annotation, "green")


def test_int_enum_attribute_accepts_value_and_name_but_not_stringified_value() -> None:
    class Priority(enum.IntEnum):
        LOW = 1
        HIGH = 2

    with register_type("Priority", Priority):

        class Example(State):
            priority: Priority

    annotation = attribute_of(Example, "priority")
    assert _validate(annotation, 1) is Priority.LOW
    assert _validate(annotation, "HIGH") is Priority.HIGH
    with pytest.raises(ValueError):
        _validate(annotation, "2")

    with pytest.raises(ValueError):
        _validate(annotation, "Missing")


# --- ReadOnly (PEP 705) ----------------------------------------------------------------


class _ReadOnlyMapping(TypedDict):
    plain: int
    qualified: ReadOnly[int]
    qualified_extension: te.ReadOnly[int]
    optional: NotRequired[ReadOnly[int]]
    also_optional: ReadOnly[NotRequired[int]]
    described: ReadOnly[Annotated[str, Description("described")]]


class _PlainMapping(TypedDict):
    plain: int
    qualified: int
    qualified_extension: int
    optional: NotRequired[int]
    also_optional: NotRequired[int]
    described: Annotated[str, Description("described")]


def test_read_only_is_resolved_as_what_it_qualifies_inside_a_typed_dict() -> None:
    class Example(State):
        mapping: _ReadOnlyMapping

    class Plain(State):
        mapping: _PlainMapping

    annotation = attribute_of(Example, "mapping")
    assert isinstance(annotation, TypedDictAttribute)
    attributes = annotation.attributes
    for name in ("plain", "qualified", "qualified_extension", "optional", "also_optional"):
        assert isinstance(attributes[name], IntegerAttribute)

    assert attributes["qualified"].required is True
    assert attributes["optional"].required is False
    assert attributes["also_optional"].required is False
    assert attributes["described"].description == "described"
    read_only_specification: Any = Example.__SPECIFICATION__
    plain_specification: Any = Plain.__SPECIFICATION__
    assert (
        read_only_specification["properties"]["mapping"]
        == (plain_specification["properties"]["mapping"])
    )


def test_typed_dict_with_read_only_keys_is_validated() -> None:
    class Example(State):
        mapping: _ReadOnlyMapping

    value: Any = {"plain": 1, "qualified": 2, "qualified_extension": 3, "described": "d"}
    assert Example(mapping=value).mapping == value

    invalid: Any = {**value, "qualified": "not an int"}
    with pytest.raises(ValidationError):
        Example(mapping=invalid)


def test_read_only_attribute_is_resolved_as_what_it_qualifies() -> None:
    # not valid where a type checker reads it, so the class is made from the annotations
    qualifier: Any = ReadOnly
    qualifier_extension: Any = te.ReadOnly
    Example: Any = type(
        "Example",
        (State,),
        {"__annotations__": {"value": qualifier[int], "extension": qualifier_extension[str]}},
    )

    assert isinstance(attribute_of(Example, "value"), IntegerAttribute)
    assert Example(value=1, extension="a").value == 1
    specification: Any = Example.__SPECIFICATION__
    assert specification["properties"] == {
        "value": {"type": "integer"},
        "extension": {"type": "string"},
    }


def test_typed_dicts_are_recognized_without_typing_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # typing_extensions is optional - without it only the TypedDicts of typing exist
    monkeypatch.setitem(sys.modules, "typing_extensions", None)
    checks: Any = vars(annotations_module)["_typeddict_checks"]()
    assert len(checks) == 1
    assert checks[0](TypedDict("Plain", {"a": int}))
