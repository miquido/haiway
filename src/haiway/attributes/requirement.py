import re
import unicodedata
from collections.abc import Collection, Iterable, Sequence, Set
from typing import Any, Self, cast, final

from haiway.attributes.path import AttributePath
from haiway.types import assign, refuse_assignment, refuse_deletion

__all__ = (
    "AttributeRequirement",
    "RequirementAnd",
    "RequirementCondition",
    "RequirementContainedIn",
    "RequirementContains",
    "RequirementContainsAny",
    "RequirementEqual",
    "RequirementNotEqual",
    "RequirementOr",
    "RequirementTextMatch",
)

_WORD_TOKEN_PATTERN = re.compile(r"\b\w+\b", re.UNICODE)


def _tokenize_text(value: str) -> Sequence[str]:
    normalized = unicodedata.normalize("NFC", value).casefold()
    return _WORD_TOKEN_PATTERN.findall(normalized)


@final
class RequirementEqual[Root]:
    """
    Condition of an attribute equal to a value.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the attribute checked
    value : Any
        The value the attribute has to be equal to
    """

    path: AttributePath[Root, Any]
    value: Any
    __slots__ = ("path", "value")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        value: Any,
    ) -> None:
        assign(self, "path", path)
        assign(self, "value", value)


@final
class RequirementNotEqual[Root]:
    """
    Condition of an attribute not equal to a value.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the attribute checked
    value : Any
        The value the attribute must not be equal to
    """

    path: AttributePath[Root, Any]
    value: Any
    __slots__ = ("path", "value")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        value: Any,
    ) -> None:
        assign(self, "path", path)
        assign(self, "value", value)


@final
class RequirementTextMatch[Root]:
    """
    Condition of a text attribute holding every word of a search term.

    Words are compared case-insensitively after Unicode normalization; their order and
    the punctuation around them do not matter.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the text attribute checked
    value : str
        The search term, its words separated by spaces or punctuation
    """

    path: AttributePath[Root, Any]
    value: str
    __slots__ = ("path", "value")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        value: str,
    ) -> None:
        assign(self, "path", path)
        assign(self, "value", value)


@final
class RequirementContains[Root]:
    """
    Condition of a collection attribute containing a value.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the collection attribute checked
    value : Any
        The value the collection has to contain
    """

    path: AttributePath[Root, Any]
    value: Any
    __slots__ = ("path", "value")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        value: Any,
    ) -> None:
        assign(self, "path", path)
        assign(self, "value", value)


@final
class RequirementContainsAny[Root]:
    """
    Condition of a collection attribute containing any of the values.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the collection attribute checked
    values : Collection[Any]
        The values of which the collection has to contain at least one
    """

    path: AttributePath[Root, Any]
    values: Collection[Any]
    __slots__ = ("path", "values")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        values: Collection[Any],
    ) -> None:
        assign(self, "path", path)
        assign(self, "values", values)


@final
class RequirementContainedIn[Root]:
    """
    Condition of an attribute being one of the values.

    Attributes
    ----------
    path : AttributePath[Root, Any]
        The path to the attribute checked
    values : Collection[Any]
        The values the attribute has to be found in
    """

    path: AttributePath[Root, Any]
    values: Collection[Any]
    __slots__ = ("path", "values")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        path: AttributePath[Root, Any],
        values: Collection[Any],
    ) -> None:
        assign(self, "path", path)
        assign(self, "values", values)


@final
class RequirementAnd[Root]:
    """
    Condition met when both requirements are met.

    Attributes
    ----------
    left : AttributeRequirement[Root]
        The requirement checked first
    right : AttributeRequirement[Root]
        The requirement checked when the first one is met
    """

    left: AttributeRequirement[Root]
    right: AttributeRequirement[Root]
    __slots__ = ("left", "right")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        left: AttributeRequirement[Root],
        right: AttributeRequirement[Root],
    ) -> None:
        assign(self, "left", left)
        assign(self, "right", right)


@final
class RequirementOr[Root]:
    """
    Condition met when either requirement is met.

    Attributes
    ----------
    left : AttributeRequirement[Root]
        The requirement checked first
    right : AttributeRequirement[Root]
        The requirement checked when the first one is not met
    """

    left: AttributeRequirement[Root]
    right: AttributeRequirement[Root]
    __slots__ = ("left", "right")

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        left: AttributeRequirement[Root],
        right: AttributeRequirement[Root],
    ) -> None:
        assign(self, "left", left)
        assign(self, "right", right)


type RequirementCondition[Root] = (
    RequirementEqual[Root]
    | RequirementNotEqual[Root]
    | RequirementTextMatch[Root]
    | RequirementContains[Root]
    | RequirementContainsAny[Root]
    | RequirementContainedIn[Root]
    | RequirementAnd[Root]
    | RequirementOr[Root]
)
"""
Condition of an ``AttributeRequirement``, one record for each kind of check.

Match on the record classes to translate a requirement into another form, such as a
query filter - each record carries exactly the data of its check.
"""


@final
class AttributeRequirement[Root]:
    """
    Represents a requirement or constraint on an attribute value.

    This class provides a way to define and check constraints on attribute values
    within State objects. It supports various comparison operations like equality,
    containment, and logical combinations of requirements.

    The class is generic over the Root type, which is the type of object that
    contains the attribute being constrained.

    Requirements can be combined using logical operators:
    - & (AND): Both requirements must be met
    - | (OR): At least one requirement must be met

    Attributes
    ----------
    condition : RequirementCondition[Root]
        What the requirement checks - one record for each kind of check, to match on
        when the requirement is translated into another form, such as a query filter
    """

    @classmethod
    def equal[Parameter](
        cls,
        value: Parameter,
        /,
        path: AttributePath[Root, Parameter] | Parameter,
    ) -> Self:
        """
        Create a requirement that an attribute equals a specific value.

        Parameters
        ----------
        value : Parameter
            The value to check equality against
        path : AttributePath[Root, Parameter] | Parameter
            The path to the attribute to check

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementEqual(
                path=cast(AttributePath[Root, Parameter], path),
                value=value,
            )
        )

    @classmethod
    def text_match(
        cls,
        value: str,
        /,
        path: AttributePath[Root, str] | str,
    ) -> Self:
        """
        Create a requirement that performs text matching on an attribute.

        Parameters
        ----------
        value : str
            The search term (can contain multiple words separated by spaces/punctuation)
        path : AttributePath[Root, str] | str
            The path to the string attribute to search in

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementTextMatch(
                path=path,
                value=value,
            )
        )

    @classmethod
    def not_equal[Parameter](
        cls,
        value: Parameter,
        /,
        path: AttributePath[Root, Parameter] | Parameter,
    ) -> Self:
        """
        Create a requirement that an attribute does not equal a specific value.

        Parameters
        ----------
        value : Parameter
            The value to check inequality against
        path : AttributePath[Root, Parameter] | Parameter
            The path to the attribute to check

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementNotEqual(
                path=cast(AttributePath[Root, Parameter], path),
                value=value,
            )
        )

    @classmethod
    def contains[Parameter](
        cls,
        value: Parameter,
        /,
        path: AttributePath[
            Root,
            Collection[Parameter] | tuple[Parameter, ...] | list[Parameter] | set[Parameter],
        ]
        | Collection[Parameter]
        | tuple[Parameter, ...]
        | list[Parameter]
        | set[Parameter],
    ) -> Self:
        """
        Create a requirement that a collection attribute contains a specific value.

        Parameters
        ----------
        value : Parameter
            The value that should be contained in the collection
        path : AttributePath[Root, Collection[Parameter] | ...] | Collection[Parameter] | ...
            The path to the collection attribute to check

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementContains(
                path=cast(AttributePath[Root, Any], path),
                value=value,
            )
        )

    @classmethod
    def contains_any[Parameter](
        cls,
        value: Collection[Parameter],
        /,
        path: AttributePath[
            Root,
            Collection[Parameter] | tuple[Parameter, ...] | list[Parameter] | set[Parameter],
        ]
        | Collection[Parameter]
        | tuple[Parameter, ...]
        | list[Parameter]
        | set[Parameter],
    ) -> Self:
        """
        Create a requirement that a collection attribute contains any of the specified values.

        Parameters
        ----------
        value : Collection[Parameter]
            The collection of values, any of which should be contained
        path : AttributePath[Root, Collection[Parameter] | ...] | Collection[Parameter] | ...
            The path to the collection attribute to check

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementContainsAny(
                path=cast(AttributePath[Root, Any], path),
                values=value,
            )
        )

    @classmethod
    def contained_in[Parameter](
        cls,
        value: Collection[Parameter],
        /,
        path: AttributePath[Root, Parameter] | Parameter,
    ) -> Self:
        """
        Create a requirement that an attribute value is contained in a specific collection.

        Parameters
        ----------
        value : Collection[Parameter]
            The collection that should contain the attribute value
        path : AttributePath[Root, Parameter] | Parameter
            The path to the attribute to check

        Returns
        -------
        Self
            A new requirement instance
        """
        assert isinstance(  # nosec: B101
            path, AttributePath
        ), "Prepare attribute path by using Self._.path.to.property or explicitly"

        return cls(
            RequirementContainedIn(
                path=cast(AttributePath[Root, Parameter], path),
                values=value,
            )
        )

    condition: RequirementCondition[Root]
    __slots__ = ("condition",)

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        condition: RequirementCondition[Root],
        /,
    ) -> None:
        """
        Initialize a requirement checking a condition.

        Parameters
        ----------
        condition : RequirementCondition[Root]
            What the requirement checks
        """
        assign(self, "condition", condition)

    def __and__(
        self,
        other: Self,
    ) -> Self:
        """
        Combine this requirement with another using logical AND.

        Creates a new requirement that is satisfied only if both this requirement
        and the other requirement are satisfied.

        Parameters
        ----------
        other : Self
            Another requirement to combine with this one

        Returns
        -------
        Self
            A new requirement representing the logical AND of both requirements
        """
        return self.__class__(
            RequirementAnd(
                left=self,
                right=other,
            )
        )

    def __or__(
        self,
        other: Self,
    ) -> Self:
        """
        Combine this requirement with another using logical OR.

        Creates a new requirement that is satisfied if either this requirement
        or the other requirement is satisfied.

        Parameters
        ----------
        other : Self
            Another requirement to combine with this one

        Returns
        -------
        Self
            A new requirement representing the logical OR of both requirements
        """
        return self.__class__(
            RequirementOr(
                left=self,
                right=other,
            )
        )

    def check(
        self,
        root: Root,
        /,
        *,
        raise_exception: bool = True,
    ) -> bool:
        """
        Check if the requirement is satisfied by the given root object.

        Parameters
        ----------
        root : Root
            The object to check the requirement against
        raise_exception : bool, default=True
            If True, raises an exception when the requirement is not met

        Returns
        -------
        bool
            True if the requirement is satisfied, False otherwise

        Raises
        ------
        ValueError
            If the requirement is not satisfied and raise_exception is True
        """
        try:
            _verify(self.condition, root)
            return True

        except Exception:
            if raise_exception:
                raise

            else:
                return False

    def filter(
        self,
        values: Iterable[Root],
    ) -> list[Root]:
        """
        Filter an iterable of values, keeping only those that satisfy this requirement.

        Parameters
        ----------
        values : Iterable[Root]
            The values to filter

        Returns
        -------
        list[Root]
            A list containing only the values that satisfy this requirement
        """
        return [value for value in values if self.check(value, raise_exception=False)]

    def __str__(self) -> str:
        text: str
        match self.condition:
            case RequirementEqual(path=path, value=value):
                text = f"{path} equal {value}"

            case RequirementNotEqual(path=path, value=value):
                text = f"{path} not_equal {value}"

            case RequirementTextMatch(path=path, value=value):
                text = f"{path} text_match {value}"

            case RequirementContains(path=path, value=value):
                text = f"{path} contains {value}"

            case RequirementContainsAny(path=path, values=values):
                text = f"{path} contains_any {values}"

            case RequirementContainedIn(path=path, values=values):
                # the order of the operands is the one the text had before conditions
                # were typed
                text = f"{values} contained_in {path}"

            case RequirementAnd(left=left, right=right):
                text = f"({left} and {right})"

            case RequirementOr(left=left, right=right):
                text = f"({left} or {right})"

        return text


# one exhaustive match over the eight conditions, each with its own check, is above the
# complexity limits by its nature - splitting it would scatter what each condition means
def _verify[Root](  # noqa: C901, PLR0912
    condition: RequirementCondition[Root],
    root: Root,
    /,
) -> None:
    match condition:
        case RequirementEqual(path=path, value=value):
            checked: Any = path(root)
            if checked != value:
                raise ValueError(f"{checked} is not equal {value} for '{path.__repr__()}'")

        case RequirementNotEqual(path=path, value=value):
            checked: Any = path(root)
            if checked == value:
                raise ValueError(f"{checked} is equal {value} for '{path.__repr__()}'")

        case RequirementTextMatch(path=path, value=value):
            checked: Any = path(root)
            if not isinstance(checked, str):
                raise ValueError(
                    f"Attribute value must be a string for like operation, got {type(checked)}"
                    f" for '{path.__repr__()}'"
                )

            search_tokens: Sequence[str] = _tokenize_text(value)
            target_tokens_set: Set[str] = set(_tokenize_text(checked))

            missing_terms = [token for token in search_tokens if token not in target_tokens_set]

            if missing_terms:
                raise ValueError(
                    f"Text search failed: '{checked}' is not like '{value}'. "
                    f"Missing tokens: {missing_terms} for '{path.__repr__()}'"
                )

        case RequirementContains(path=path, value=value):
            checked: Any = path(root)
            if value not in checked:
                raise ValueError(f"{checked} does not contain {value} for '{path.__repr__()}'")

        case RequirementContainsAny(path=path, values=values):
            checked: Any = path(root)
            if not any(element in checked for element in values):
                raise ValueError(
                    f"{checked} does not contain any of {values} for '{path.__repr__()}'"
                )

        case RequirementContainedIn(path=path, values=values):
            checked: Any = path(root)
            if checked not in values:
                raise ValueError(f"{values} does not contain {checked} for '{path.__repr__()}'")

        case RequirementAnd(left=left, right=right):
            left.check(root)
            right.check(root)

        case RequirementOr(left=left, right=right):
            # the left side fails as `check` tells, a path meeting no subject included
            if not left.check(root, raise_exception=False):
                right.check(root)
