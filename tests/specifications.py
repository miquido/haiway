from collections.abc import Mapping, Sequence
from typing import Any

from haiway.types.guards import is_mapping, is_sequence


def node_at(specification: object, /, *path: str | int) -> object:
    """
    The node of a JSON schema under the given path, failing the test when there is none.

    A specification is a union of typed dictionaries, one for each kind of a node, so which
    keys a node has is known from the test alone.
    """
    node: Any = specification
    for key in path:
        node = node[key]

    return node


def nodes_at(specification: object, /, *path: str | int) -> Sequence[Any]:
    """The list of nodes under the given path, such as the alternatives of ``anyOf``."""
    nodes: object = node_at(specification, *path)
    assert is_sequence(nodes)
    return nodes


def entries_at(specification: object, /, *path: str | int) -> Mapping[Any, Any]:
    """The nodes by name under the given path, such as the ``properties`` of an object."""
    entries: object = node_at(specification, *path)
    assert is_mapping(entries)
    return entries
