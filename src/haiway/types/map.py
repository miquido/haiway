"""Utilities for working with immutable mapping-like objects."""

import json
from typing import Any, Self, final, override

from haiway.types.guards import is_mapping
from haiway.types.mapping_base import (
    MapBase,
    plain_repr,
    refuse_attribute_assignment,
    refuse_attribute_deletion,
    refuse_clear,
    refuse_in_place_union,
    refuse_item_assignment,
    refuse_item_deletion,
    refuse_pop,
    refuse_popitem,
    refuse_setdefault,
    refuse_update,
)
from haiway.types.strict_json import refused_constant

__all__ = ("Map",)


@final
class Map[Key, Element](MapBase[Key, Element]):
    """
    Immutable mapping with JSON helpers and persistent-style merges.

    ``Map`` subclasses the builtin ``frozendict``. It behaves like a normal mapping
    for reads, but all mutating operations raise ``AttributeError``. Merge operators
    create new ``Map`` instances instead of changing the original object.
    """

    __slots__ = ()

    @classmethod
    def from_json(
        cls,
        value: str | bytes,
        /,
    ) -> Self:
        """
        Deserialize a JSON object into a ``Map`` instance.

        Parameters
        ----------
        value : str | bytes
            JSON payload expected to decode to an object.

        Returns
        -------
        Self
            Immutable mapping containing the decoded key-value pairs.

        Raises
        ------
        ValueError
            If the payload does not decode to a JSON object or holds ``NaN``,
            ``Infinity``, ``-Infinity`` or a number beyond what a float holds, which are
            not json.
        """
        match json.loads(
            value,
            parse_constant=refused_constant,
        ):
            case {**values}:
                return cls(values)

            case other:
                raise ValueError(
                    f"Invalid json - decoded '{type(other).__name__}', expected object"
                )

    def to_str(self) -> str:
        """
        Return the string representation of the map.

        Returns
        -------
        str
            Human-readable representation identical to ``str(self)``.
        """
        return self.__str__()

    def to_json(
        self,
    ) -> str:
        """
        Serialize the map into a JSON object string.

        The contents are encoded as they are - a ``Map`` holds whatever it was
        given and ``from_json`` validates nothing on the way back, so there is
        no spelling to convert values into which reading them back would
        restore. Keys and values json can't encode raise here instead. The output is
        compact, with no space after ``,`` and ``:``.

        Returns
        -------
        str
            JSON encoding of the mapping contents.

        Raises
        ------
        TypeError
            If any key or value has no JSON representation.
        ValueError
            If a float, a key included, is infinite or ``nan`` - json has no spelling
            for it.
        """
        return json.dumps(self, separators=(",", ":"), allow_nan=False)

    # a `frozendict` spells itself with the name of its class, which is not how the
    # mapping it replaces has ever been printed. its hash is the one of `frozendict`:
    # as hashable as the contents are, a value which is not raises `TypeError`
    @override
    def __repr__(self) -> str:
        return plain_repr(self)

    __setattr__ = refuse_attribute_assignment
    __delattr__ = refuse_attribute_deletion
    __setitem__ = refuse_item_assignment
    __delitem__ = refuse_item_deletion
    clear = refuse_clear
    pop = refuse_pop
    popitem = refuse_popitem
    setdefault = refuse_setdefault
    update = refuse_update

    @override
    def __or__(
        self,
        other: Any,
    ) -> Any:
        if not is_mapping(other):
            return NotImplemented

        return self.__class__({**self, **other})

    @override
    def __ror__(
        self,
        other: Any,
    ) -> Any:
        if not is_mapping(other):
            return NotImplemented

        return self.__class__({**other, **self})

    __ior__ = refuse_in_place_union

    @override
    def copy(self) -> Self:
        return self  # Map is immutable, no need to provide an actual copy

    def __copy__(self) -> Self:
        return self  # Map is immutable, no need to provide an actual copy

    def __deepcopy__(
        self,
        memo: dict[int, Any] | None,
    ) -> Self:
        return self  # Map is immutable, no need to provide an actual copy
