from collections.abc import Mapping, Sequence
from typing import (
    Any,
    Literal,
    NotRequired,
    Required,
    TypedDict,
    final,
)

__all__ = (
    "Specification",
    "TypeSpecification",
)


# a specification which recursive references point to carries the anchor naming it,
# spelled with the functional form - `$anchor` is not a valid identifier
AnchoredSpecification = TypedDict(
    "AnchoredSpecification",
    {
        "$anchor": NotRequired[str],
    },
    total=False,
)


# the constraints of JSON Schema for each kind of a value - haiway generates few of them, the rest
# is there for a declared `Specification`
class NumberConstraints(TypedDict, total=False):
    minimum: NotRequired[int | float]
    maximum: NotRequired[int | float]
    exclusiveMinimum: NotRequired[int | float]
    exclusiveMaximum: NotRequired[int | float]
    multipleOf: NotRequired[int | float]


class StringConstraints(TypedDict, total=False):
    minLength: NotRequired[int]
    maxLength: NotRequired[int]
    pattern: NotRequired[str]


class ArrayConstraints(TypedDict, total=False):
    minItems: NotRequired[int]
    maxItems: NotRequired[int]
    uniqueItems: NotRequired[bool]


class ObjectConstraints(TypedDict, total=False):
    minProperties: NotRequired[int]
    maxProperties: NotRequired[int]


# each constraint applies to the values of its own kind, so any of them may stand next to
# many types
@final
class AlternativesSpecification(
    AnchoredSpecification,
    NumberConstraints,
    StringConstraints,
    ArrayConstraints,
    ObjectConstraints,
    total=False,
):
    type: Required[
        Sequence[Literal["string", "number", "integer", "boolean", "null", "object", "array"]]
    ]
    description: NotRequired[str]


@final
class NoneSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["null"]]
    description: NotRequired[str]


@final
class BoolSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["boolean"]]
    description: NotRequired[str]


@final
class IntegerSpecification(AnchoredSpecification, NumberConstraints, total=False):
    type: Required[Literal["integer"]]
    description: NotRequired[str]


@final
class NumberSpecification(AnchoredSpecification, NumberConstraints, total=False):
    type: Required[Literal["number"]]
    description: NotRequired[str]


@final
class StringSpecification(AnchoredSpecification, StringConstraints, total=False):
    type: Required[Literal["string"]]
    format: NotRequired[
        Literal[
            "uri",
            "path",
            "uuid",
            "date",
            "time",
            "date-time",
            "duration",
        ]
    ]
    contentEncoding: NotRequired[Literal["base64"]]
    description: NotRequired[str]


@final
class StringEnumSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["string"]]
    enum: Required[Sequence[str]]
    description: NotRequired[str]


@final
class IntegerEnumSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["integer"]]
    enum: Required[Sequence[int]]
    description: NotRequired[str]


@final
class NumberEnumSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["number"]]
    enum: Required[Sequence[float]]
    description: NotRequired[str]


@final
class BoolEnumSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["boolean"]]
    enum: Required[Sequence[bool]]
    description: NotRequired[str]


@final
class EnumSpecification(AnchoredSpecification, total=False):
    enum: Required[Sequence[Any]]
    description: NotRequired[str]


@final
class UnionSpecification(AnchoredSpecification, total=False):
    anyOf: Required[Sequence[TypeSpecification]]
    description: NotRequired[str]


@final
class ArraySpecification(AnchoredSpecification, ArrayConstraints, total=False):
    type: Required[Literal["array"]]
    items: NotRequired[TypeSpecification]
    description: NotRequired[str]


@final
class TupleSpecification(AnchoredSpecification, total=False):
    type: Required[Literal["array"]]
    prefixItems: Required[Sequence[TypeSpecification]]
    items: Required[Literal[False]]
    minItems: Required[int]
    maxItems: Required[int]
    uniqueItems: NotRequired[bool]
    description: NotRequired[str]


@final
class OpenTupleSpecification(AnchoredSpecification, ArrayConstraints, total=False):
    type: Required[Literal["array"]]
    prefixItems: Required[Sequence[TypeSpecification]]
    items: Required[TypeSpecification]
    description: NotRequired[str]


@final
class DictSpecification(AnchoredSpecification, ObjectConstraints, total=False):
    type: Required[Literal["object"]]
    additionalProperties: Required[TypeSpecification]
    propertyNames: NotRequired[TypeSpecification]
    required: NotRequired[Sequence[str]]
    description: NotRequired[str]


@final
class ObjectSpecification(AnchoredSpecification, ObjectConstraints, total=False):
    type: Required[Literal["object"]]
    properties: Required[Mapping[str, TypeSpecification]]
    additionalProperties: Required[Literal[False]]
    required: NotRequired[Sequence[str]]
    title: NotRequired[str]
    description: NotRequired[str]


@final
class AnyObjectSpecification(AnchoredSpecification, ObjectConstraints, total=False):
    type: Required[Literal["object"]]
    additionalProperties: Required[Literal[True]]
    description: NotRequired[str]


ReferenceSpecification = TypedDict(
    "ReferenceSpecification",
    {
        "$ref": Required[str],
        "description": NotRequired[str],
    },
    total=False,
)

# JSON-schema compatible
type TypeSpecification = (
    AlternativesSpecification
    | UnionSpecification
    | NoneSpecification
    | StringEnumSpecification
    | StringSpecification
    | IntegerEnumSpecification
    | IntegerSpecification
    | BoolEnumSpecification
    | NumberEnumSpecification
    | NumberSpecification
    | BoolSpecification
    | EnumSpecification
    | TupleSpecification
    | OpenTupleSpecification
    | ArraySpecification
    | ObjectSpecification
    | DictSpecification
    | AnyObjectSpecification
    | ReferenceSpecification
)


@final
class Specification:
    """
    Wrapper for a JSON-schema-like ``TypeSpecification`` fragment.

    Haiway consumes ``Specification`` most commonly through
    ``typing.Annotated[...]`` on ``State`` fields. The wrapper keeps the schema
    fragment typed, but it does not deeply validate every schema
    keyword beyond requiring a non-empty specification object.

    Parameters
    ----------
    specification : TypeSpecification
        Underlying schema fragment describing the accepted serialized structure.

    Raises
    ------
    ValueError
        If an empty specification is provided.


    Examples
    --------
    >>> with_specification: Annotated[str, Specification(...)]
    """

    __slots__ = ("specification",)

    def __init__(
        self,
        specification: TypeSpecification,
        /,
    ) -> None:
        # an empty one is no valid type, an untyped caller can still give it
        if not specification:  # ty: ignore[redundant-condition] - checked at runtime
            raise ValueError("Specification can't be empty")

        self.specification: TypeSpecification
        self.specification = specification
