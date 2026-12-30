from abc import abstractmethod
from collections import deque
from collections.abc import Mapping, MutableMapping, Sequence
from copy import copy
from typing import (
    Any,
    Final,
    Protocol,
    Self,
    TypeIs,
    final,
    get_origin,
    get_type_hints,
    overload,
    override,
    runtime_checkable,
)

from haiway.attributes.annotations import (
    AliasAttribute,
    AttributeAnnotation,
    CustomAttribute,
    MappingAttribute,
    MissingAttribute,
    NoneAttribute,
    ObjectAttribute,
    OpenTupleAttribute,
    SequenceAttribute,
    SetAttribute,
    TupleAttribute,
    TypedDictAttribute,
    UnionAttribute,
    ValidableAttribute,
    resolve_annotation_attribute,
)
from haiway.attributes.generics import type_parameters_of
from haiway.attributes.validation import ValidationError
from haiway.types import Missing, assign, refuse_assignment, refuse_deletion

__all__ = ("AttributePath",)


@runtime_checkable
class AttributePathComponent(Protocol):
    """
    Base for components in an attribute path.

    This class defines the interface for components that make up an attribute path,
    such as property access, sequence item access, or mapping item access.
    Each component knows how to access and update values at its position in the path.
    """

    @abstractmethod
    def path_str(
        self,
        current: str | None = None,
        /,
    ) -> str:
        """
        Convert this path component to a string representation.

        Parameters
        ----------
        current : str | None
            The current path string to append to

        Returns
        -------
        str
            String representation of the path including this component
        """

    @abstractmethod
    def serialized(self) -> str | int:
        """
        Get the form of this component found in serialized data.

        Returns
        -------
        str | int
            The alias (or the name when there is none) of a property, the key of
            a mapping item as a string, the index of a sequence item
        """

    @abstractmethod
    def access(
        self,
        subject: object,
        /,
    ) -> object:
        """
        Access the property value from the subject.

        Parameters
        ----------
        subject : Any
            The object to access the property from

        Returns
        -------
        Any
            The value of the property

        Raises
        ------
        AttributeError
            If the property doesn't exist on the subject
        """

    @abstractmethod
    def assigning(
        self,
        subject: object,
        /,
        value: object,
    ) -> object:
        """
        Create a new object with an updated value at this path component.

        Parameters
        ----------
        subject : Any
            The original object to update
        value : Any
            The new value to assign at this path component

        Returns
        -------
        Any
            A new object with the updated value

        Raises
        ------
        TypeError
            If the subject cannot be updated with the given value
        """


@final
class PropertyAttributePathComponent:
    _subject: type[Any]
    _name: str
    _key: str
    __slots__ = (
        "_key",
        "_name",
        "_subject",
    )

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        subject: type[Any],
        name: str,
        key: str,
    ) -> None:
        assign(self, "_subject", subject)
        assign(self, "_name", name)
        assign(self, "_key", key)

    def path_str(
        self,
        current: str | None = None,
        /,
    ) -> str:
        """
        Convert this property component to a string representation.

        Parameters
        ----------
        current : str | None
            The current path string to append to

        Returns
        -------
        str
            String representation with the property appended
        """
        if current in (None, ""):
            return self._name

        else:
            return f"{current}.{self._name}"

    def serialized(self) -> str:
        return self._key

    def access(
        self,
        subject: object,
        /,
    ) -> object:
        """
        Access the property value from the subject.

        Parameters
        ----------
        subject : Any
            The object to access the property from

        Returns
        -------
        Any
            The value of the property

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it
        AttributeError
            If the subject lacks the property
        """
        _expect_subject(subject, self._subject, self._name)
        return getattr(subject, self._name)

    def assigning(
        self,
        subject: object,
        /,
        value: object,
    ) -> object:
        """
        Create a new subject with an updated property value.

        Parameters
        ----------
        subject : Any
            The original object
        value : Any
            The new value for the property

        Returns
        -------
        Any
            A new object with the updated property value

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it, or doesn't
            support property updates
        """
        _expect_subject(subject, self._subject, self._name)
        if _replaceable(subject):
            return subject.__replace__(**{self._name: value})

        updated: Any = copy(subject)
        setattr(updated, self._name, value)
        return updated


@final
class SequenceItemAttributePathComponent:
    """
    Path component for accessing items in a sequence by index.

    This component represents sequence item access using index notation (seq[index])
    in an attribute path. It provides type-safe access and updates for sequence items.
    """

    _subject: type[Sequence[Any]]
    _index: int
    __slots__ = (
        "_index",
        "_subject",
    )

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        subject: type[Sequence[Any]],
        index: int,
    ) -> None:
        assign(self, "_subject", subject)
        assign(self, "_index", index)

    def path_str(
        self,
        current: str | None = None,
        /,
    ) -> str:
        """
        Convert this sequence item component to a string representation.

        Parameters
        ----------
        current : str | None
            The current path string to append to

        Returns
        -------
        str
            String representation with the sequence index appended
        """
        return f"{current or ''}[{self._index}]"

    def serialized(self) -> int:
        return self._index

    def access(
        self,
        subject: Any,  # noqa: ANN401 - checked below to be what the path declares
        /,
    ) -> object:
        """
        Access the sequence item from the subject.

        Parameters
        ----------
        subject : Any
            The sequence to access the item from

        Returns
        -------
        Any
            The value at the specified index

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it
        IndexError
            If the index is out of bounds
        """
        _expect_subject(subject, self._subject, self._index)
        return subject[self._index]

    def assigning(
        self,
        subject: Any,  # noqa: ANN401 - checked below to be what the path declares
        /,
        value: object,
    ) -> object:
        """
        Create a new sequence with an updated item value.

        Parameters
        ----------
        subject : Any
            The original sequence
        value : Any
            The new value for the item

        Returns
        -------
        Any
            A new sequence with the updated item

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it, or doesn't
            support item updates
        """
        _expect_subject(subject, self._subject, self._index)
        items: list[Any] = list(subject)
        items[self._index] = value
        return subject.__class__(items)


@final
class MappingItemAttributePathComponent:
    _subject: type[Mapping[Any, Any]]
    _key: str | int
    __slots__ = (
        "_key",
        "_subject",
    )

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        *,
        subject: type[Mapping[Any, Any]],
        key: str | int,
    ) -> None:
        assign(self, "_subject", subject)
        assign(self, "_key", key)

    def path_str(
        self,
        current: str | None = None,
        /,
    ) -> str:
        """
        Convert this mapping item component to a string representation.

        Parameters
        ----------
        current : str | None
            The current path string to append to

        Returns
        -------
        str
            String representation with the mapping key appended
        """
        return f"{current or ''}[{self._key}]"

    def serialized(self) -> str:
        return str(self._key)

    def access(
        self,
        subject: Any,  # noqa: ANN401 - checked below to be what the path declares
        /,
    ) -> object:
        """
        Access the mapping item from the subject.

        Parameters
        ----------
        subject : Any
            The mapping to access the item from

        Returns
        -------
        Any
            The value associated with the key

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it
        KeyError
            If the key doesn't exist in the mapping
        """
        _expect_subject(subject, self._subject, self._key)
        return subject[self._key]

    def assigning(
        self,
        subject: Any,  # noqa: ANN401 - checked below to be what the path declares
        /,
        value: object,
    ) -> object:
        """
        Create a new mapping with an updated item value.

        Parameters
        ----------
        subject : Any
            The original mapping
        value : Any
            The new value for the item

        Returns
        -------
        Any
            A new mapping with the updated item

        Raises
        ------
        TypeError
            If the subject is not of the type the path declares for it, or doesn't
            support item updates
        """
        _expect_subject(subject, self._subject, self._key)
        items: dict[Any, Any] = dict(subject)
        items[self._key] = value
        return subject.__class__(items)


def _nominal(expected: type[Any], /) -> type[Any]:
    # isinstance of a specialized State validates the values of all of its attributes
    # against the type arguments - a path only needs the class of what it walks through,
    # not its content, so it is checked against the generic the specialization derives from
    if getattr(expected, "__SPECIALIZED__", False):
        return expected.__origin__

    return expected


def _expect_subject(
    subject: object,
    expected: type[Any],
    component: str | int,
    /,
) -> None:
    # what the annotation promised is checked, whether assertions run or not - a subject
    # of another type would otherwise be read or rebuilt as if it was the declared one
    if not isinstance(subject, _nominal(expected)):
        raise TypeError(
            f"AttributePath used on unexpected subject of"
            f" '{type(subject).__name__}' instead of '{expected.__name__}' for '{component}'"
        )


@final
class AttributePath[Root, Attribute]:
    """
    Represents a path to an attribute within a nested structure.

    AttributePath enables type-safe attribute access and updates for complex
    nested structures, particularly State objects. It provides a fluent interface
    for building paths using attribute access (obj.attr) and item access (obj[key])
    syntax.

    The class is generic over two type parameters:
    - Root: The type of the root object the path starts from
    - Attribute: The type of the attribute the path points to

    AttributePaths are immutable and can be reused. When applied to different
    root objects, they will access the same nested path in each object.

    Examples
    --------
    Creating paths:
    ```python
    # Access user.name
    User._.name

    # Access users[0].address.city
    User._.users[0].address.city

    # Access data["key"]
    Data._["key"]
    ```

    Using paths:
    ```python
    # Get value
    name = User._.name(user)

    # Create an updated copy with a nested change
    updated = User._.profile.preferences["locale"](user, "pl")
    ```
    """

    __slots__ = (
        "__children__",
        "__components__",
        "__node__",
        "__root__",
    )

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion

    def __init__(
        self,
        root: type[Root],
        /,
        *components: AttributePathComponent,
        attribute: AttributeAnnotation,
    ) -> None:
        """
        Initialize a new attribute path.

        Parameters
        ----------
        root : type[Root]
            The State class this path starts from
        *components : AttributePathComponent
            Path components defining the traversal from root to attribute
        attribute : AttributeAnnotation
            The attribute at the end of this path, as resolved by its class
        """
        self.__root__: type[Root]
        assign(self, "__root__", root)
        self.__components__: Sequence[AttributePathComponent]
        assign(self, "__components__", components)
        # the attribute the path points to, as its class resolved it
        self.__node__: AttributeAnnotation
        assign(self, "__node__", attribute)
        # a path is immutable, so the one reached by an attribute or an item is always the
        # same - it is made once and kept, instead of resolving its annotation again
        self.__children__: MutableMapping[Any, AttributePath[Root, Any]]
        assign(self, "__children__", {})

    @property
    def components(self) -> Sequence[str]:
        """
        Get the components of this path as strings.

        Returns
        -------
        Sequence[str]
            String representations of each path component
        """
        return tuple(component.path_str() for component in self.__components__)

    @property
    def serialized_components(self) -> Sequence[str | int]:
        """
        Get the components of this path as they appear in serialized data.

        Properties resolve to the alias declared for the field, falling back to
        the attribute name when there is none. Mapping keys are returned as
        strings and sequence indices as integers, so the result can be used to
        build queries or filters against stored data, i.e. the output of
        ``to_mapping``.

        Returns
        -------
        Sequence[str | int]
            Serialized form of each path component
        """
        return tuple(component.serialized() for component in self.__components__)

    @override
    def __str__(self) -> str:
        """
        Get a string representation of this path.

        The string starts empty and builds up by appending each component.

        Returns
        -------
        str
            A string representation of the path (e.g., ``"attr1.attr2[0]"``)
        """
        path: str = ""
        for component in self.__components__:
            path = component.path_str(path)

        return path

    @override
    def __repr__(self) -> str:
        """
        Get a detailed string representation of this path.

        Unlike __str__, this includes the root type name at the beginning.

        Returns
        -------
        str
            A detailed string representation of the path (e.g., "User.name[0]")
        """
        path: str = self.__root__.__name__
        for component in self.__components__:
            path = component.path_str(path)

        return path

    def __getattr__(
        self,
        name: str,
    ) -> AttributePath[Root, Any]:
        """
        Extend the path with property access to the specified attribute.

        This method is called when using dot notation (path.attribute) on an
        AttributePath instance. It creates a new AttributePath that includes
        the additional property access.

        Parameters
        ----------
        name : str
            The attribute name to access

        Returns
        -------
        AttributePath
            A new AttributePath extended with the attribute access

        Raises
        ------
        AttributeError
            If the attribute is not found or cannot be accessed
        """
        children: MutableMapping[Any, AttributePath[Root, Any]] = self.__children__
        if (known := children.get(name)) is not None:
            return known

        try:
            return object.__getattribute__(self, name)

        except AttributeError, KeyError:
            pass  # continue

        if name.startswith("_"):
            raise AttributeError(f"Accessing private/special attribute paths ({name}) is forbidden")

        component: AttributePathComponent
        node: AttributeAnnotation
        try:
            component, node = _attribute_step(self.__node__, name, self)

        except TypeError as exc:
            # an attribute which can't be reached is an AttributeError, as `hasattr` expects
            raise AttributeError(str(exc), name=name, obj=self) from exc

        extended: AttributePath[Root, Any] = AttributePath(
            self.__root__,
            *self.__components__,
            component,
            attribute=node,
        )
        # the first of several threads to get here decides, all of them get its path
        return children.setdefault(name, extended)

    def __getitem__(
        self,
        key: str | int,
    ) -> AttributePath[Root, Any]:
        """
        Extend the path with item access using the specified key.

        This method is called when using item access notation (path[key]) on an
        AttributePath instance. It creates a new AttributePath that includes the
        additional item access component.

        Parameters
        ----------
        key : str | int
            The key or index to access. String and integer keys are supported
            for mappings; integer indices are supported for sequences and
            tuples.

        Returns
        -------
        AttributePath
            A new AttributePath extended with the item access component

        Raises
        ------
        TypeError
            If the key type is incompatible with the attribute type or if the
            attribute type does not support item access
        """
        # the items of the same kind, from the same path, are the same path
        item: tuple[str, str | int] = (type(key).__name__, key)
        children: MutableMapping[Any, AttributePath[Root, Any]] = self.__children__
        if (known := children.get(item)) is not None:
            return known

        component: AttributePathComponent
        node: AttributeAnnotation
        component, node = _item_step(self.__node__, key, self)
        extended: AttributePath[Root, Any] = AttributePath(
            self.__root__,
            *self.__components__,
            component,
            attribute=node,
        )
        # the keys of items are whatever the code indexes with, so what is kept is bounded -
        # the attributes of a class are not, they can't outgrow its annotations. the bound
        # is checked before keeping, so threads keeping at the same time may overshoot it
        # by their number - it is there to stop growth, not to be exact. below it, the first
        # path kept for an item is the one every thread gets
        if len(children) < _ITEM_PATHS_KEPT:
            return children.setdefault(item, extended)

        # past the bound nothing more is kept and each use may make a path of its own - an
        # item kept by another thread meanwhile is still the one given when it is found
        return children.get(item, extended)

    @overload
    def __call__(
        self,
        source: Root,
        /,
    ) -> Attribute: ...

    @overload
    def __call__(
        self,
        source: Root,
        /,
        updated: Attribute,
    ) -> Root: ...

    def __call__(
        self,
        root: Root,
        /,
        updated: Attribute | Missing = Missing,
    ) -> Root | Attribute:
        """
        Read the value at this path or return an updated root object.

        Parameters
        ----------
        root : Root
            Root object against which the path should be resolved.
        updated : Attribute | Missing, default=Missing
            When provided, the path is updated immutably and a new root object
            is returned. When omitted, the current value at the path is
            returned.

        Returns
        -------
        Root | Attribute
            The resolved attribute value, or a new root object when ``updated``
            is provided.

        Raises
        ------
        ValidationError
            If ``updated`` is refused by the validation of the State attribute
            it replaces - reported at its whole path from ``root``. Values
            given to other objects along the path, such as dataclasses, are
            taken as their own ``__replace__`` or attribute assignment takes
            them.
        AttributeError
            If the current subject lacks an attribute the path names.
        KeyError
            If a mapping key component is missing from the current subject.
        IndexError
            If a sequence index component is out of bounds for the current
            subject.
        TypeError
            If ``root``, or a subject along the path, is not of the type the
            path declares for it, if the path of the root itself is given a
            value which is not a root, or if updating a path component requires
            an unsupported subject or value type.
        """
        if not isinstance(root, _nominal(self.__root__)):
            raise TypeError(
                f"AttributePath '{self.__repr__()}' used on unexpected root of "
                f"'{type(root).__name__}' instead of '{self.__root__.__name__}'"
            )

        if updated is not Missing:
            if not self.__components__:  # the path is the root itself - it is what replaces it
                # the value replaces the root, so all of it is checked - not only its class
                if not isinstance(updated, self.__root__):
                    raise TypeError(
                        f"AttributePath '{self.__repr__()}' used with unexpected value of "
                        f"'{type(updated).__name__}' instead of '{self.__root__.__name__}'"
                    )

                return updated

            resolved: Any = root
            updates_stack: deque[tuple[Any, AttributePathComponent]] = deque()
            for component in self.__components__:
                updates_stack.append((resolved, component))
                resolved = component.access(resolved)

            updated_value: Any = updated
            while updates_stack:
                subject, component = updates_stack.pop()
                try:
                    updated_value = component.assigning(
                        subject,
                        value=updated_value,
                    )

                except ValidationError as exc:
                    # the failure is reported from the subject updated - the components
                    # leading to it complete its path from the root
                    error: ValidationError = exc
                    for _, outer in reversed(updates_stack):
                        error = error.prefixed(_segment(outer))

                    raise error from exc.cause

            return updated_value  # ty: ignore[invalid-explicit-return] - made anew from the root

        else:
            resolved: Any = root
            for component in self.__components__:
                resolved = component.access(resolved)

            return resolved  # ty: ignore[invalid-explicit-return] - typed by the path, reached dynamically


def _segment(component: AttributePathComponent, /) -> str:
    # the spelling of a component within a path - the one `path_str` gives it
    return component.path_str("_")[1:]


_ITEM_PATHS_KEPT: Final[int] = 256


def _present(
    node: AttributeAnnotation,
    /,
    path: AttributePath[Any, Any],
) -> AttributeAnnotation:
    # what a subject of `node` is when the path goes on through it - read from the tree
    # the class resolved, never from typing forms again
    match node:
        case AliasAttribute():
            return _present(node.resolved, path)

        case ValidableAttribute():
            return _present(node.attribute, path)

        case UnionAttribute():
            # only an optional is gone through - absent values have nothing to reach, any
            # other alternative would make the attribute reached depend on the value
            present: Sequence[AttributeAnnotation] = tuple(
                alternative
                for alternative in node.alternatives
                if not isinstance(alternative, NoneAttribute | MissingAttribute)
            )
            if len(present) != 1:
                raise TypeError(
                    f"AttributePath '{path!r}' can't be extended through '{node.type_name}'"
                    " - only an optional of a single type can be gone through"
                )

            return _present(present[0], path)

        case _:
            return node


def _attribute_step(
    node: AttributeAnnotation,
    name: str,
    /,
    path: AttributePath[Any, Any],
) -> tuple[AttributePathComponent, AttributeAnnotation]:
    # the component reaching the attribute `name` of a subject of `node`, together with
    # the attribute it reaches
    match _present(node, path):
        case ObjectAttribute() as present:
            attribute: AttributeAnnotation | None = present.attributes.get(name)
            if attribute is None:
                raise AttributeError(
                    f"AttributePath '{path!r}' can't be extended - '{present.type_name}'"
                    f" has no attribute '{name}'"
                )

            return (
                PropertyAttributePathComponent(
                    subject=present.base,
                    name=name,
                    key=name if attribute.alias is None else attribute.alias,
                ),
                attribute,
            )

        case CustomAttribute() as present:
            return (
                PropertyAttributePathComponent(
                    subject=present.base,
                    name=name,
                    key=name,
                ),
                _custom_attribute(present, name, path),
            )

        case TypedDictAttribute() as present:
            raise AttributeError(
                f"AttributePath '{path!r}' can't be extended by attribute '{name}'"
                f" of '{present.type_name}' - keys of a TypedDict are reached as items,"
                f" ['{name}']"
            )

        case present:
            raise AttributeError(
                f"AttributePath '{path!r}' can't be extended by attribute '{name}'"
                f" of '{present.type_name}'"
            )


def _item_step(
    node: AttributeAnnotation,
    key: str | int,
    /,
    path: AttributePath[Any, Any],
) -> tuple[AttributePathComponent, AttributeAnnotation]:
    # the component reaching the item `key` of a subject of `node`, together with the
    # attribute it reaches
    match _present(node, path), key:
        case TypedDictAttribute() as present, str():
            item: AttributeAnnotation | None = present.attributes.get(key)
            if item is None:
                raise TypeError(
                    f"AttributePath '{path!r}' can't be extended - '{present.type_name}'"
                    f" has no key '{key}'"
                )

            return (
                MappingItemAttributePathComponent(
                    subject=Mapping,
                    key=key,
                ),
                item,
            )

        case MappingAttribute() as present, _:
            return (
                MappingItemAttributePathComponent(
                    subject=get_origin(present.base) or present.base,
                    key=key,
                ),
                present.values,
            )

        case SequenceAttribute() as present, int():
            return (
                SequenceItemAttributePathComponent(
                    subject=get_origin(present.base) or present.base,
                    index=key,
                ),
                present.values,
            )

        case TupleAttribute() as present, int() if (
            -len(present.values) <= key < len(present.values)
        ):
            return (
                SequenceItemAttributePathComponent(
                    subject=get_origin(present.base) or present.base,
                    index=key,
                ),
                present.values[key],
            )

        case OpenTupleAttribute() as present, int():
            return (
                SequenceItemAttributePathComponent(
                    subject=get_origin(present.base) or present.base,
                    index=key,
                ),
                _open_tuple_element(present, key, path),
            )

        case SetAttribute(), _:
            raise TypeError(f"AttributePath '{path!r}' can't reach items of a set by position")

        case present, _:
            raise TypeError(
                f"AttributePath '{path!r}' can't be extended by item [{key!r}]"
                f" of '{present.type_name}'"
            )


def _open_tuple_element(
    node: OpenTupleAttribute,
    index: int,
    /,
    path: AttributePath[Any, Any],
) -> AttributeAnnotation:
    # a position counted from the side of the elements which are always there - from the
    # other side, the elements around the variadic part could all be at it
    if 0 <= index < len(node.leading):
        return node.leading[index]

    if -len(node.trailing) <= index < 0:
        return node.trailing[index]

    if (index >= 0 and not node.trailing) or (index < 0 and not node.leading):
        return node.variadic

    raise TypeError(
        f"AttributePath '{path!r}' can't tell the element at [{index}]"
        f" of '{node.type_name}' - it depends on the length of the tuple"
    )


def _custom_attribute(
    node: CustomAttribute,
    name: str,
    /,
    path: AttributePath[Any, Any],
) -> AttributeAnnotation:
    # a class validation does not look into answers for its own annotations - resolved
    # the way any annotation is, its type parameters bound to the arguments it was given
    try:
        return resolve_annotation_attribute(
            get_type_hints(node.base, include_extras=True)[name],
            module=node.base.__module__,
            resolved_parameters={
                parameter.__name__: argument
                for parameter, argument in zip(
                    type_parameters_of(node.base),
                    node.parameters,
                    strict=False,
                )
            },
        )

    except (KeyError, NameError) as exc:
        raise AttributeError(
            f"AttributePath '{path!r}' can't be extended - the annotation of '{name}'"
            f" within '{node.type_name}' is not accessible"
        ) from exc


class _Replaceable(Protocol):
    # `copy.replace` support - what State implements
    def __replace__(self, **changes: object) -> Self: ...


def _replaceable(value: object, /) -> TypeIs[_Replaceable]:
    # what a runtime checkable protocol tells, without its far costlier check
    return hasattr(value, "__replace__")
