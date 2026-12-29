from collections.abc import Callable
from functools import partial
from os import getenv as os_getenv
from typing import Any, Literal, final, overload

from haiway.types.frozen import assign, refuse_assignment, refuse_deletion, same_copy, same_deepcopy
from haiway.types.missing import Missing

__all__ = (
    "ComputedDefault",
    "ConstantDefault",
    "Default",
    "DefaultEnv",
    "DefaultFactory",
    "DefaultValue",
)


@final
class ConstantDefault:
    """
    Default which is the very same value for every instance.

    Made by ``Default(value)`` rather than constructed directly. The owning ``State``
    type calls the instance to resolve the value of a field which was not given, the
    value can then be validated once and kept by the class. ``ConstantDefault(Missing)``
    declares no default at all. Instances are immutable.

    Parameters
    ----------
    value : Any
        Value given to every instance.
    """

    value: Any
    __slots__ = ("value",)

    def __init__(
        self,
        value: object,
    ) -> None:
        assign(self, "value", value)

    def __call__(self) -> Any:  # noqa: ANN401 - of the type of the field it is a default of
        return self.value

    __copy__ = same_copy
    __deepcopy__ = same_deepcopy
    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion


@final
class ComputedDefault:
    """
    Default which is computed anew for every instance.

    Made by ``Default(factory=...)``, ``DefaultFactory`` and ``DefaultEnv`` rather than
    constructed directly. The owning ``State`` type calls the instance, which calls the
    factory, every time it resolves the value of a field which was not given. Instances
    are immutable.

    Parameters
    ----------
    factory : Callable[[], Any]
        Callable producing the value, called once for each resolution.
    """

    factory: Callable[[], Any]
    __slots__ = ("factory",)

    def __init__(
        self,
        factory: Callable[[], Any],
    ) -> None:
        assign(self, "factory", factory)

    def __call__(self) -> Any:  # noqa: ANN401 - of the type of the field it is a default of
        return self.factory()

    __copy__ = same_copy
    __deepcopy__ = same_deepcopy
    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion


type DefaultValue = ConstantDefault | ComputedDefault


@overload
def Default[Value](
    default: Value,
) -> Value: ...


@overload
def Default[Value](
    *,
    factory: Callable[[], Value],
) -> Value: ...


def Default[Value](
    default: Value | Missing = Missing,
    *,
    factory: Callable[[], Value] | Missing = Missing,
) -> Any:
    """Create a field default resolver for ``State`` types.

    The returned object is a ``ConstantDefault`` or, with ``factory``, a
    ``ComputedDefault``, disguised as ``Value`` so
    static type checkers treat the annotated field as its resolved runtime type.
    Haiway consumes it while constructing a ``State``
    subclass; it is not a descriptor and it does not defer resolution until
    attribute access. See ``DefaultFactory`` for a factory called with arguments
    and ``DefaultEnv`` for a value read from an environment variable.

    Parameters
    ----------
    default : Value | Missing, optional
        Literal value used when ``factory`` is not supplied.
    factory : Callable[[], Value] | Missing, optional
        Callable that is executed on demand to produce the default value.

    Returns
    -------
    Value
        A typed field marker - the ``ConstantDefault`` or ``ComputedDefault``.

    Raises
    ------
    AssertionError
        If both a literal and a factory are provided.
    """
    if factory is Missing:
        return ConstantDefault(default)

    else:
        assert default is Missing  # nosec: B101

        return ComputedDefault(factory)


def DefaultFactory[**Args, Value](
    factory: Callable[Args, Value],
    /,
    *args: Args.args,
    **kwargs: Args.kwargs,
) -> Value:
    """Create a default produced by calling ``factory`` with the given arguments.

    Equivalent to ``Default(factory=lambda: factory(*args, **kwargs))``, without
    the lambda. The call is made every time the default is resolved, the
    arguments are evaluated once, when the class is defined.

    Parameters
    ----------
    factory : Callable[Args, Value]
        Callable producing the default value.
    *args : Args.args
        Positional arguments passed to ``factory``.
    **kwargs : Args.kwargs
        Keyword arguments passed to ``factory``.

    Returns
    -------
    Value
        A typed field marker - the ``ComputedDefault``.

    Examples
    --------
    >>> tags: Sequence[str] = DefaultFactory(tuple, ("a", "b"))
    """
    return ComputedDefault(  # ty: ignore[invalid-explicit-return] - a marker disguised as the value
        partial(factory, *args, **kwargs) if args or kwargs else factory
    )


@overload
def DefaultEnv(
    name: str,
    /,
    *,
    required: Literal[True],
) -> str: ...


@overload
def DefaultEnv[Value](
    name: str,
    /,
    *,
    required: Literal[True],
    mapping: Callable[[str], Value],
) -> Value: ...


@overload
def DefaultEnv[Fallback](
    name: str,
    /,
    *,
    fallback: Fallback,
) -> str | Fallback: ...


@overload
def DefaultEnv[Value, Fallback](
    name: str,
    /,
    *,
    fallback: Fallback,
    mapping: Callable[[str], Value],
) -> Value | Fallback: ...


def DefaultEnv[Value = str, Fallback = None](
    name: str,
    /,
    *,
    fallback: Fallback | Missing = Missing,
    required: bool = False,
    mapping: Callable[[str], Any] | Missing = Missing,
) -> Value | Fallback:
    """Create a default read from an environment variable.

    The variable is read when the owning object is constructed, not when the
    class is defined, so ``load_env`` and test monkeypatching both apply
    regardless of import order. What happens when it is not set has to be stated
    explicitly, either with a fallback or by marking it as required.

    Parameters
    ----------
    name : str
        Name of the environment variable.
    fallback : Any | Missing, optional
        Fallback used when the variable is not set. ``Missing`` makes the value
        optional, which requires the field to accept ``Missing``. It is not
        passed through ``mapping``.
    required : bool, default=False
        Raise when the variable is not set instead of using a fallback.
    mapping : Callable[[str], Any] | Missing, optional
        Transformation converting the raw value to the type of the field, such
        as ``int`` or ``parse_bool``.

    Returns
    -------
    Any
        A typed field marker - the ``ComputedDefault``.

    Raises
    ------
    AssertionError
        If ``required`` is combined with a fallback.
    ValueError
        When resolving, if a required variable is not set or ``mapping`` rejects
        its value.

    Examples
    --------
    >>> host: str = DefaultEnv("SERVICE_HOST", fallback="localhost")
    >>> port: int = DefaultEnv("SERVICE_PORT", mapping=int, required=True)
    """
    assert not required or fallback is Missing  # nosec: B101

    def resolve() -> object:
        value: str | None = os_getenv(name)
        if value is None:
            if required:
                raise ValueError(f"Required environment value `{name}` is missing!")

            return fallback

        if mapping is not Missing:
            try:
                return mapping(value)

            except Exception as exc:
                raise ValueError(f"Environment value `{name}` is not valid!") from exc

        return value

    return ComputedDefault(resolve)  # ty: ignore[invalid-explicit-return] - a marker disguised as the value
