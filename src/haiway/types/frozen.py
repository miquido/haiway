from collections.abc import Callable
from typing import Any, NoReturn

__all__ = (
    "assign",
    "refuse_assignment",
    "refuse_deletion",
    "same_copy",
    "same_deepcopy",
)

assign: Callable[[object, str, Any], None] = object.__setattr__


def refuse_assignment(
    self: object,
    name: str,
    value: object,
    /,
) -> NoReturn:
    """Guard making an instance refuse to rebind its attributes.

    Assigned as ``__setattr__`` of a final, slotted class which binds its values from
    ``__init__`` through ``assign`` (``object.__setattr__``). A class which fills one of
    its slots later, as ``HTTPResponse`` does with its body, still refuses every
    assignment from outside.

    Raises
    ------
    AttributeError
        Always.
    """
    raise AttributeError(
        f"Can't modify immutable {type(self).__name__}, attribute - '{name}' cannot be modified"
    )


def refuse_deletion(
    self: object,
    name: str,
    /,
) -> NoReturn:
    """Guard making an instance refuse to delete its attributes.

    Assigned as ``__delattr__`` of a final, slotted class whose attributes are never deleted.

    Raises
    ------
    AttributeError
        Always.
    """
    raise AttributeError(
        f"Can't modify immutable {type(self).__name__}, attribute - '{name}' cannot be deleted"
    )


def same_copy[Value](
    self: Value,
    /,
) -> Value:
    """Copy of an instance which can't change - the instance itself.

    Assigned as ``__copy__`` of a final, slotted class which can't change from outside.
    """
    return self


def same_deepcopy[Value](
    self: Value,
    memo: dict[int, Any] | None,
    /,
) -> Value:
    """Deep copy of an instance which can't change - the instance itself.

    Assigned as ``__deepcopy__`` of a final, slotted class which can't change from outside.
    """
    return self
