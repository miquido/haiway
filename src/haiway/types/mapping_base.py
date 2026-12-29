from collections.abc import Mapping
from reprlib import recursive_repr
from typing import TYPE_CHECKING, NoReturn

__all__ = (
    "MapBase",
    "plain_repr",
    "refuse_attribute_assignment",
    "refuse_attribute_deletion",
    "refuse_clear",
    "refuse_in_place_union",
    "refuse_item_assignment",
    "refuse_item_deletion",
    "refuse_pop",
    "refuse_popitem",
    "refuse_setdefault",
    "refuse_update",
)

# The builtin `frozendict` is what an immutable mapping is made of - it can't be mutated
# through the `dict` methods the way a `dict` subclass can. A type checker is told it is a
# `dict`, which is the interface it has for reading.
if TYPE_CHECKING:
    MapBase = dict

else:
    MapBase = frozendict


@recursive_repr()
def plain_repr[Key, Element](
    mapping: Mapping[Key, Element],
) -> str:
    """The way a `dict` is printed, which `frozendict` does with the name of its class."""
    return repr({**mapping})


def refuse_attribute_assignment(
    self: object,
    name: str,
    value: object,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}"
        f" attribute - '{name}' cannot be modified"
    )


def refuse_attribute_deletion(
    self: object,
    name: str,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}"
        f" attribute - '{name}' cannot be deleted"
    )


def refuse_item_assignment(
    self: object,
    key: object,
    value: object,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__} item - '{key}' cannot be modified"
    )


def refuse_item_deletion(
    self: object,
    key: object,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__} item - '{key}' cannot be deleted"
    )


def refuse_clear(self: object) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, clear is not supported"
    )


def refuse_pop(
    self: object,
    key: object,
    default: object = None,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, pop is not supported"
    )


def refuse_popitem(self: object) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, popitem is not supported"
    )


def refuse_setdefault(
    self: object,
    key: object,
    default: object = None,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, setdefault is not supported"
    )


def refuse_update(
    self: object,
    *updates: object,
    **kwargs: object,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, update is not supported"
    )


def refuse_in_place_union(
    self: object,
    other: object,
    /,
) -> NoReturn:
    raise AttributeError(
        f"Can't modify immutable {self.__class__.__qualname__}, |= is not supported"
    )
