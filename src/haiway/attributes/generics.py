import annotationlib
import collections.abc
import threading
import types
import typing
from collections.abc import Mapping, MutableMapping, Sequence
from datetime import date, datetime
from typing import (
    Any,
    Final,
    ParamSpec,
    TypeAliasType,
    TypeVar,
    TypeVarTuple,
    final,
    get_args,
    get_origin,
)

__all__ = (
    "QUALIFIERS",
    "Variance",
    "VariancesCell",
    "alias_value",
    "annotated_member_subclass",
    "argument_variances",
    "bind_type_arguments",
    "check_type_arguments",
    "is_annotated",
    "is_open_type_argument",
    "parameter_variances",
    "peel_alias",
    "refused_self_specialization",
    "stands_for_wrapper",
    "type_parameters_of",
    "unannotated",
    "unspecialized_bindings",
    "unspecialized_defaults",
    "unspecialized_type",
)

# the qualifiers of a TypedDict key, which only stand for the annotation they wrap
QUALIFIERS: Final[frozenset[Any]] = frozenset(
    (typing.Required, typing.NotRequired, typing.Final, typing.ReadOnly)
)

type Variance = typing.Literal["co", "contra", "inv"]


@final
class VariancesCell:
    """
    Where a generic State keeps the variances of its parameters once they are worked out.

    The class can't be changed after it is made, the cell can. What it holds is
    published as a whole, in a single assignment, so a thread reading it never finds
    a part of it.

    Attributes
    ----------
    variances : Mapping[str, Variance] | None
        The variance of each type parameter by its name, ``None`` until worked out.
    """

    __slots__ = ("variances",)

    def __init__(self) -> None:
        self.variances: Mapping[str, Variance] | None = None

    def publish(
        self,
        variances: Mapping[str, Variance],
        /,
    ) -> None:
        # worked out twice at the same time, either result is complete and equal to the
        # other - whichever is assigned last is the one kept
        if self.variances is None:
            self.variances = variances


def type_parameters_of(
    cls: type[Any] | TypeAliasType,
    /,
) -> Sequence[Any]:
    """
    The type parameters of a generic class, however they are declared.

    Parameters
    ----------
    cls : type[Any] | TypeAliasType
        Generic class, declared as ``class Box[T]`` or as ``class Box(Generic[T])``, or a
        generic type alias.

    Returns
    -------
    Sequence[Any]
        Its type parameters in the order they were declared, none if it is not generic.
    """
    # `class Box[T]` has them as `__type_params__`, `class Box(Generic[T])` does not
    return getattr(cls, "__type_params__", ()) or getattr(cls, "__parameters__", ())


def refused_self_specialization(
    cls: type[Any],
    /,
) -> TypeError:
    """
    The error of a generic class specialized within its own declaration.

    Parameters
    ----------
    cls : type[Any]
        Generic class being declared, which does not exist yet to be specialized.

    Returns
    -------
    TypeError
        Error to raise, naming the only reference to the class which can be made - the one
        given its own parameters.
    """
    parameters: str = ", ".join(_parameter_name(parameter) for parameter in type_parameters_of(cls))
    return TypeError(
        f"{cls.__name__} can't be specialized within its own declaration - only"
        f" {cls.__name__}[{parameters}], its own parameters, refers to itself"
    )


def _parameter_name(
    parameter: TypeVar | ParamSpec | TypeVarTuple,
    /,
) -> str:
    if isinstance(parameter, TypeVarTuple):
        return f"*{parameter.__name__}"

    return parameter.__name__


def unspecialized_defaults(
    cls: type[Any] | TypeAliasType,
    /,
) -> Mapping[str, Any]:
    """What the parameters of a generic class or type alias stand for when not specialized.

    The parameters which declare a default (PEP 696) stand for it, each in terms of
    the ones before it. A parameter without one is left out, and stands for
    its bound, or for anything.
    """
    bound: dict[str, Any] = {}
    defaults: dict[str, Any] = {}
    for parameter in type_parameters_of(cls):
        has_default: Any = getattr(parameter, "has_default", None)
        if has_default is None or not has_default():
            continue

        default: Any = unannotated(parameter.__default__)
        if isinstance(parameter, TypeVarTuple):
            # `*Ts = *tuple[int, str]` - the arguments it stands for, as a tuple
            elements: Sequence[Any] = get_args(default)
            if get_origin(default) is typing.Unpack:
                elements = get_args(elements[0]) if elements else ()

            if Ellipsis in elements:
                # of any length - bound as it is when it is given, `*tuple[int, ...]`
                default = tuple[_normalized(default)]  # ty: ignore[invalid-type-form] - a runtime form
            else:
                default = tuple[*elements]  # ty: ignore[invalid-type-form] - a runtime form

        value: Any = _substituted(_normalized(default), bound)
        bound[parameter.__name__] = value
        defaults[parameter.__name__] = value

    return defaults


def unannotated(
    annotation: object,
    /,
) -> object:
    """
    Read what a declaration of a type parameter stands for, ``Annotated`` ignored.

    The bound, the constraints and the default of a type parameter are types, not
    attributes - what an ``Annotated`` carries there is dropped.

    Parameters
    ----------
    annotation : Any
        Bound, constraint or default of a type parameter.

    Returns
    -------
    Any
        The annotation without the outermost ``Annotated``, looked through type
        aliases, generic ones included - the annotation itself when there is none.
    """
    if get_origin(annotation) is typing.Annotated:
        return unannotated(get_args(annotation)[0])

    if (peeled := peel_alias(annotation)) is not None:
        return unannotated(peeled[1])

    return annotation


def is_annotated(
    annotation: object,
    /,
) -> bool:
    """
    Tell whether an annotation is an ``Annotated``, also as a type alias of one.

    Parameters
    ----------
    annotation : Any
        Annotation to inspect, looked through the qualifiers of a TypedDict key
        and type aliases.

    Returns
    -------
    bool
        ``True`` when the annotation ends with ``Annotated``.
    """
    # looks through what only stands for another annotation - an alias, a qualifier of a
    # TypedDict key - to the `Annotated` it ends with, if any
    visited: set[int] = set()
    current: Any = annotation
    while True:
        origin: Any = get_origin(current)
        if origin is typing.Annotated:
            return True

        if origin in QUALIFIERS:
            current = get_args(current)[0]

        elif isinstance(origin, TypeAliasType):
            current = origin

        elif isinstance(current, TypeAliasType) and id(current) not in visited:
            visited.add(id(current))
            current = alias_value(current)

        else:
            return False


def peel_alias(
    annotation: object,
    /,
) -> tuple[TypeAliasType, Any] | None:
    """
    Peel a type alias which ends with ``Annotated`` or a qualifier, whatever it is given.

    Parameters
    ----------
    annotation : Any
        Annotation to inspect, a type alias or a generic one specialized.

    Returns
    -------
    tuple[TypeAliasType, Any] | None
        The alias and what it stands for - its value, with each of its parameters
        replaced by the argument bound to it, by the order the parameters were declared
        in. A generic alias which is not specialized is given what each parameter stands
        for - its default, its bound, its constraints or anything, any number of anything
        for a variadic one, as ``unspecialized_bindings`` gives them. ``None`` when the
        annotation is not an alias of one.

    Raises
    ------
    TypeError
        When the arguments do not match the parameters of the alias.
    """
    alias: Any
    given: tuple[Any, ...] | None
    if isinstance(annotation, TypeAliasType):
        alias, given = annotation, None

    elif isinstance(alias := get_origin(annotation), TypeAliasType):
        given = get_args(annotation)

    else:
        return None

    if not stands_for_wrapper(alias):
        return None

    return alias, _given_value(alias, given)


def _given_value(
    alias: TypeAliasType,
    # its arguments, nothing when it is not specialized
    given: tuple[Any, ...] | None,
    /,
) -> object:
    value: Any = alias_value(alias)
    if not alias.__type_params__:
        return value

    bindings: Sequence[tuple[Any, Any]] = (
        unspecialized_bindings(alias) if given is None else bind_type_arguments(alias, given)[0]
    )
    bound: Mapping[str, Any] = {parameter.__name__: argument for parameter, argument in bindings}
    if isinstance(value, TypeVar):
        return bound.get(value.__name__, value)  # the value is the parameter itself

    if not (parameters := getattr(value, "__parameters__", ())):
        return value  # nothing of the value is left to be given an argument

    arguments: list[Any] = []
    # the value takes its arguments in the order its parameters first appear, which is not
    # the order they were declared in, and does not list the ones it does not use
    for parameter in parameters:
        argument: Any = bound.get(parameter.__name__, parameter)
        if isinstance(parameter, TypeVarTuple):
            arguments.extend(argument)  # the arguments it stands for, spliced in place

        elif isinstance(parameter, ParamSpec) and isinstance(argument, tuple):
            arguments.append(list(argument))

        else:
            arguments.append(argument)

    return value[tuple(arguments)]


def stands_for_wrapper(
    alias: TypeAliasType,
    /,
) -> bool:
    """
    Tell whether a type alias ends with what only wraps the annotation of an attribute.

    Parameters
    ----------
    alias : TypeAliasType
        Type alias to inspect, looked through any number of other aliases.

    Returns
    -------
    bool
        ``True`` when the alias stands for ``Annotated`` or a qualifier of a TypedDict
        key.
    """
    visited: set[int] = set()
    current: Any = alias
    while True:
        if isinstance(origin := get_origin(current), TypeAliasType):
            current = origin

        if not isinstance(current, TypeAliasType) or id(current) in visited:
            break

        visited.add(id(current))
        current = alias_value(current)

    return get_origin(current) in QUALIFIERS or is_annotated(current)


def alias_value(
    alias: TypeAliasType,
    /,
) -> object:
    """
    Read the value of a type alias.

    Parameters
    ----------
    alias : TypeAliasType
        Type alias to read.

    Returns
    -------
    Any
        The value of the alias. What it refers to which is not defined yet is left as a
        forward reference.

    Raises
    ------
    AttributeError
        When the value refers to an attribute which does not exist, naming the alias.
    """
    try:
        return alias.__value__

    except AttributeError as error:
        raise AttributeError(
            f"{error} within the value of type alias '{alias.__name__}'",
            name=error.name,
            obj=error.obj,
        ) from error

    except NameError:
        # the value is evaluated lazily, when the names it refers to may not exist yet - a
        # class being created is not bound in its module. what is not defined is left as a
        # reference, resolved the way any other is
        return annotationlib.call_evaluate_function(
            alias.evaluate_value,
            annotationlib.Format.FORWARDREF,
        )


def unspecialized_type(
    parameter: TypeVar | ParamSpec,
    /,
) -> object:
    """
    What a type parameter stands for when it is not given an argument.

    Parameters
    ----------
    parameter : TypeVar | ParamSpec
        The parameter, its default is not taken into account.

    Returns
    -------
    Any
        Its bound, any one of its constraints or anything - any signature for a
        ``ParamSpec``.
    """
    if isinstance(parameter, ParamSpec):
        return Ellipsis

    if parameter.__bound__ is not None:
        return unannotated(parameter.__bound__)

    if parameter.__constraints__:
        return typing.Union[  # noqa: UP007  # built from a tuple
            tuple(unannotated(constraint) for constraint in parameter.__constraints__)
        ]

    return Any


def unspecialized_bindings(
    alias: TypeAliasType,
    /,
) -> Sequence[tuple[Any, Any]]:
    """
    What each parameter of a generic type alias stands for when it is not specialized.

    Parameters
    ----------
    alias : TypeAliasType
        Generic type alias used without its arguments.

    Returns
    -------
    Sequence[tuple[Any, Any]]
        Each parameter with what it stands for, as ``bind_type_arguments`` gives them: its
        default, or what the parameter stands for given nothing - a variadic one for any
        number of anything, as the tuple of the arguments it stands for. Each is written in
        terms of what the parameters before it stand for.
    """
    defaults: Mapping[str, Any] = unspecialized_defaults(alias)
    bound: dict[str, Any] = {}
    bindings: list[tuple[Any, Any]] = []
    for parameter in alias.__type_params__:
        argument: Any
        if isinstance(parameter, TypeVarTuple):
            argument = get_args(defaults.get(parameter.__name__, tuple[*tuple[Any, ...]]))

        else:
            argument = (
                _substituted(defaults[parameter.__name__], bound)
                if parameter.__name__ in defaults
                else unspecialized_type(parameter)
            )
            bound[parameter.__name__] = argument

        bindings.append((parameter, argument))

    return bindings


def is_open_type_argument(
    argument: object,
    /,
) -> bool:
    """
    Whether an argument is a parameter itself, leaving the specialization unfinished.

    Parameters
    ----------
    argument : Any
        Argument a generic class is subscripted with.

    Returns
    -------
    bool
        True for a ``TypeVar``, ``ParamSpec``, ``TypeVarTuple`` or the unpacked ``*Ts``.
    """
    if isinstance(argument, TypeVar | ParamSpec | TypeVarTuple):
        return True

    # `*Ts` - the unpacked variadic parameter
    return get_origin(argument) is typing.Unpack and isinstance(get_args(argument)[0], TypeVarTuple)


def bind_type_arguments(
    cls: type[Any] | TypeAliasType,
    given: tuple[Any, ...],
    /,
) -> tuple[Sequence[tuple[Any, Any]], tuple[Any, ...]]:
    """Match the arguments of a specialization with the parameters of the class.

    Fills the parameters which declare a default, gives a variadic parameter
    whatever the others leave over, and spells the argument of a ``ParamSpec`` as
    a tuple - which, unlike the list it is written as, can be hashed.

    Returns
    -------
    tuple[Sequence[tuple[Any, Any]], tuple[Any, ...]]
        Each parameter with the argument bound to it - a tuple for a variadic one -
        and the same arguments flattened, in the order they were given.

    Raises
    ------
    TypeError
        If there are too few or too many arguments for the parameters.
    """
    parameters: Sequence[Any] = type_parameters_of(cls)
    variadic_at: int | None = next(
        (i for i, parameter in enumerate(parameters) if isinstance(parameter, TypeVarTuple)),
        None,
    )

    arguments: list[Any] = [_normalized(argument) for argument in given]
    # a lone parameter is a signature - `Handler[int, str]` is `Handler[[int, str]]`
    lone: bool = len(parameters) == 1 and isinstance(parameters[0], ParamSpec)
    if lone and not _is_signature(arguments):
        # nothing given is not an empty signature when the parameter declares its default
        if arguments or not parameters[0].has_default():
            arguments = [tuple(arguments)]

    bindings: list[tuple[Any, Any]] = []
    if variadic_at is None:
        arguments.extend(_defaults(parameters, arguments))
        if len(arguments) != len(parameters):
            raise TypeError(
                f"{cls.__name__} takes {len(parameters)} type arguments, {len(given)} given"
            )

        bindings = list(zip(parameters, arguments, strict=True))

    else:
        before: Sequence[Any] = parameters[:variadic_at]
        after: Sequence[Any] = parameters[variadic_at + 1 :]
        if len(arguments) < len(before) + len(after):
            raise TypeError(
                f"{cls.__name__} takes at least {len(before) + len(after)} type arguments,"
                f" {len(given)} given"
            )

        variadic_end: int = len(arguments) - len(after)
        bindings = [
            *zip(before, arguments[: len(before)], strict=True),
            (parameters[variadic_at], tuple(arguments[len(before) : variadic_end])),
            *zip(after, arguments[variadic_end:], strict=True),
        ]

    # what was given, with the defaults - a variadic parameter takes its share of it
    return bindings, tuple(arguments)


def _normalized(
    argument: object,
    /,
) -> object:
    # the argument of a `ParamSpec` is written as a list, which can't be hashed
    if isinstance(argument, list):
        return tuple(argument)

    # `Unpack[tuple[X, ...]]` is `*tuple[X, ...]` - one variant however it is spelled
    if get_origin(argument) is typing.Unpack:
        unpacked: Any = get_args(argument)[0]
        if get_origin(unpacked) is tuple:
            return next(iter(unpacked))

    return argument


def _is_signature(
    arguments: Sequence[Any],
    /,
) -> bool:
    # the one argument a `ParamSpec` can be given as it is
    return len(arguments) == 1 and (
        arguments[0] is Ellipsis
        or isinstance(arguments[0], tuple | ParamSpec)
        or get_origin(arguments[0]) is typing.Concatenate
    )


def _defaults(
    parameters: Sequence[Any],
    given: Sequence[Any],
    /,
) -> Sequence[Any]:
    # a default may be written in terms of the parameters before it
    bound: dict[str, Any] = {
        parameter.__name__: argument for parameter, argument in zip(parameters, given, strict=False)
    }
    defaults: list[Any] = []
    for parameter in parameters[len(given) :]:
        if not parameter.has_default():
            break  # the rest is missing, and reported as such

        default: Any = _substituted(_normalized(unannotated(parameter.__default__)), bound)
        bound[parameter.__name__] = default
        defaults.append(default)

    return defaults


def _substituted(
    annotation: Any,  # noqa: ANN401 - any annotation, subscripted when it is generic
    bound: Mapping[str, Any],
    /,
) -> object:
    if isinstance(annotation, TypeVar):
        return bound.get(annotation.__name__, annotation)

    parameters: Sequence[Any] = getattr(annotation, "__parameters__", ())
    names: Sequence[Any] = [getattr(parameter, "__name__", "") for parameter in parameters]
    if parameters and all(name in bound for name in names):
        try:
            return annotation[tuple(bound[name] for name in names)]

        except TypeError:
            return annotation  # not something which can be filled in

    return annotation


def argument_variances(
    cls: type[Any],
    count: int,
    /,
) -> Sequence[Variance]:
    """
    The variance of each of the arguments a specialization of the class was given.

    Parameters
    ----------
    cls : type[Any]
        Generic class which was specialized.
    count : int
        Number of arguments the specialization has, flattened - a variadic parameter
        takes the ones the others leave over.

    Returns
    -------
    Sequence[Variance]
        The variance of the parameter each argument is bound to, in the order given.
    """
    variances: Mapping[str, Variance] = parameter_variances(cls)
    parameters: Sequence[Any] = type_parameters_of(cls)
    result: list[Variance] = []
    for parameter in parameters:
        # a variadic parameter takes the arguments the others leave over
        copies: int = count - (len(parameters) - 1) if isinstance(parameter, TypeVarTuple) else 1
        variance: Variance = variances[parameter.__name__]
        result.extend(variance for _ in range(copies))

    return result


def parameter_variances(
    cls: type[Any],
    /,
) -> Mapping[str, Variance]:
    """
    The variance of each type parameter of a generic class, by the name of it.

    A declared one is honored. A parameter whose variance is inferred - the way
    ``class Box[T]`` does - is worked out from where it is used by the attributes:
    only ever read from, it is covariant, which is all an immutable ``State``
    can do with it. The parameter of an argument of a callable is where it is
    given, and it is contravariant there. A parameter declared without a variance
    keeps being covariant, as the instances can't be changed.

    Parameters
    ----------
    cls : type[Any]
        Generic class.

    Returns
    -------
    Mapping[str, Variance]
        ``"co"``, ``"contra"`` or ``"inv"`` for each parameter, by its name.
    """
    kept: VariancesCell | None = cls.__dict__.get("__VARIANCES__")  # ty: ignore[unsound-assignment] - declared by the metaclass
    if kept is not None and (cached := kept.variances) is not None:
        return cached

    computing: set[type[Any]] = _computing_variances()
    # what is worked out while another class is, leans on it not being known yet
    outermost: bool = not computing
    computing.add(cls)  # a class using itself adds nothing to what it is worked out from
    try:
        return _worked_out_variances(cls, keep=outermost)

    finally:
        computing.discard(cls)


def _worked_out_variances(
    cls: type[Any],
    /,
    keep: bool,
) -> Mapping[str, Variance]:
    variances: MutableMapping[str, Variance] = {}
    annotations: Mapping[str, Any] = getattr(cls, "__ANNOTATED__", {})
    for parameter in type_parameters_of(cls):
        if getattr(parameter, "__contravariant__", False):
            variances[parameter.__name__] = "contra"

        elif getattr(parameter, "__covariant__", False) or not getattr(
            parameter, "__infer_variance__", False
        ):
            variances[parameter.__name__] = "co"

        else:
            variances[parameter.__name__] = _inferred_variance(parameter, annotations)

    # a class which is not declared yet has no annotations to read the use of a
    # parameter from - what is worked out then is not kept. a generic State is made
    # with the mapping they are kept in, as the class itself can't be changed
    kept: VariancesCell | None = cls.__dict__.get("__VARIANCES__")  # ty: ignore[unsound-assignment] - declared by the metaclass
    if keep and kept is not None:
        kept.publish(variances)

    return variances


def _inferred_variance(
    parameter: TypeVar | ParamSpec | TypeVarTuple,
    annotations: Mapping[str, Any],
    /,
) -> Variance:
    seen: set[bool] = set()  # True - where it is read from, False - where it is given
    for annotation in annotations.values():
        _collect_positions(annotation, parameter.__name__, True, seen, 0)

    if seen == {False}:
        return "contra"

    if seen == {True, False}:
        return "inv"

    return "co"


_MAX_DEPTH: int = 16
_state = threading.local()


def _computing_variances() -> set[type[Any]]:
    # the classes being worked out by this thread - another one has its own
    computing: set[type[Any]] | None = getattr(_state, "computing", None)
    if computing is None:
        computing = set()
        _state.computing = computing

    return computing


def _collect_positions(
    annotation: object,
    name: str,
    positive: bool,
    seen: set[bool],
    depth: int,
    /,
) -> None:
    if depth > _MAX_DEPTH:
        return  # a recursive annotation - what was found so far decides

    if isinstance(annotation, TypeVar | TypeVarTuple | ParamSpec):
        if annotation.__name__ == name:
            seen.add(positive)

        return

    origin: Any = get_origin(annotation)
    if origin is None:
        return

    arguments: Sequence[Any] = get_args(annotation)
    if origin in (collections.abc.Callable, typing.Callable):
        _collect_callable_positions(arguments, name, positive, seen, depth)

    elif isinstance(origin, TypeAliasType):
        _collect_alias_positions(origin, arguments, name, positive, seen, depth)

    elif getattr(origin, "__ANNOTATED__", None) is not None:
        if origin not in _computing_variances():
            _collect_state_positions(origin, arguments, name, positive, seen, depth)

        # else: a class being worked out, used by itself or by one it uses - nothing new

    else:
        # `Annotated` carries its metadata along as arguments, which are not types
        for argument in arguments[:1] if origin is typing.Annotated else arguments:
            _collect_positions(argument, name, positive, seen, depth + 1)


def _collect_alias_positions(
    alias: TypeAliasType,
    arguments: Sequence[Any],
    name: str,
    positive: bool,
    seen: set[bool],
    depth: int,
    /,
) -> None:
    # `type Callback[T] = Callable[[T], None]` - an argument is used the way the alias
    # uses its parameter, which is what its value says
    for parameter, argument in zip(alias.__type_params__, arguments, strict=False):
        used: set[bool] = set()
        _collect_positions(alias.__value__, parameter.__name__, True, used, depth + 1)
        for read in used:
            _collect_positions(argument, name, positive if read else not positive, seen, depth + 1)


def _collect_callable_positions(
    arguments: Sequence[Any],
    name: str,
    positive: bool,
    seen: set[bool],
    depth: int,
    /,
) -> None:
    # the arguments of a callable are given to it - the other way around
    given: Sequence[Any] = ()
    if arguments and isinstance(arguments[0], list | tuple):
        given = arguments[0]

    elif arguments and isinstance(arguments[0], ParamSpec):
        given = (arguments[0],)  # `Callable[P, R]` - all of its arguments are given to it

    elif arguments and get_origin(arguments[0]) is typing.Concatenate:
        given = get_args(arguments[0])  # the types before the signature, and the signature

    for argument in given:
        _collect_positions(argument, name, not positive, seen, depth + 1)

    for argument in arguments[1:]:
        _collect_positions(argument, name, positive, seen, depth + 1)


def _collect_state_positions(
    origin: type[Any],
    arguments: Sequence[Any],
    name: str,
    positive: bool,
    seen: set[bool],
    depth: int,
    /,
) -> None:
    # another generic State - an argument is used the way that State uses its parameter
    # a variadic parameter takes several arguments - each one has its own variance
    variances: Sequence[Variance] = argument_variances(origin, len(arguments))
    for variance, argument in zip(variances, arguments, strict=False):
        match variance:
            case "co":
                _collect_positions(argument, name, positive, seen, depth + 1)

            case "contra":
                _collect_positions(argument, name, not positive, seen, depth + 1)

            case "inv":
                _collect_positions(argument, name, True, seen, depth + 1)
                _collect_positions(argument, name, False, seen, depth + 1)


def check_type_arguments(
    cls: type[Any] | TypeAliasType,
    bindings: Sequence[tuple[Any, Any]],
    /,
) -> None:
    """Refuse arguments which no parameter of a generic class or type alias can take.

    Parameters
    ----------
    cls : type[Any] | TypeAliasType
        Generic class or type alias being specialized.
    bindings : Sequence[tuple[Any, Any]]
        Each parameter with the argument bound to it, as ``bind_type_arguments`` gives
        them.

    Raises
    ------
    TypeError
        When an argument does not satisfy the bound or the constraints of its
        parameter, a ``TypeVarTuple`` is given ``...``, or a ``ParamSpec`` is given
        anything but a signature.
    """
    for parameter, argument in bindings:
        if isinstance(parameter, TypeVarTuple):
            for element in argument:
                if element is Ellipsis:
                    raise TypeError(
                        f"{cls.__name__} can't be specialized with '...' - '{parameter.__name__}'"
                        " is a TypeVarTuple taking types, an unbounded tuple of them is"
                        " spelled `*tuple[X, ...]`"
                    )

                _check_type_argument(cls, parameter, element)

        elif isinstance(parameter, ParamSpec):
            _check_parameter_specification(cls, parameter, argument)

        else:
            _check_type_argument(cls, parameter, argument)


def _check_parameter_specification(
    cls: type[Any] | TypeAliasType,
    parameter: ParamSpec,
    argument: object,
    /,
) -> None:
    # the signature a callable is parametrized by - the types of its arguments,
    # an ellipsis for any of them, or the parameter of another generic
    if (
        argument is Ellipsis
        or isinstance(argument, tuple | ParamSpec)
        or get_origin(argument) is typing.Concatenate
    ):
        return

    raise TypeError(
        f"{cls.__name__} can't be specialized with '{_type_name(argument)}' -"
        f" '{parameter.__name__}' is a ParamSpec taking a list of types, `...` or"
        " a ParamSpec"
    )


def _check_type_argument(
    cls: type[Any] | TypeAliasType,
    parameter: TypeVar | TypeVarTuple,
    argument: object,
    /,
) -> None:
    # a variant is distinguished by its arguments, so one which can never hold a
    # value of the declared type is refused where it is spelled out, rather than
    # surfacing as a validation failure of every value it is ever given
    bound: Any = unannotated(getattr(parameter, "__bound__", None))
    constraints: Sequence[Any] = tuple(
        unannotated(constraint) for constraint in getattr(parameter, "__constraints__", ())
    )
    if bound is not None and not _satisfies(argument, bound):
        raise TypeError(
            f"{cls.__name__} can't be specialized with '{_type_name(argument)}' -"
            f" '{parameter.__name__}' is bound to '{_type_name(bound)}'"
        )

    if constraints and not any(_satisfies(argument, constraint) for constraint in constraints):
        raise TypeError(
            f"{cls.__name__} can't be specialized with '{_type_name(argument)}' -"
            f" '{parameter.__name__}' is constrained to"
            f" {', '.join(repr(_type_name(constraint)) for constraint in constraints)}"
        )


def _type_name(
    annotation: object,
    /,
) -> str:
    # a union as it is written, by the names of its members
    if get_origin(annotation) in (typing.Union, types.UnionType):
        return " | ".join(
            "None"
            if member is types.NoneType
            else str(member)
            if get_args(member)
            else _type_name(member)
            for member in get_args(annotation)
        )

    return getattr(annotation, "__name__", None) or str(annotation)  # ty: ignore[unsound-return] - a name is a str


def _satisfies(  # noqa: PLR0911
    argument: object,
    bound: object,
    /,
    # aliases already standing for what they are given - met again within themselves,
    # they add nothing to what the rest of their value decides
    expanded: frozenset[TypeAliasType] = frozenset(),
) -> bool:
    if argument is Any or bound is Any or isinstance(argument, str | TypeVar):
        return True  # nothing to decide against - a forward reference, an open parameter

    argument = type(None) if argument is None else argument
    bound = type(None) if bound is None else bound

    # an alias is checked by what it stands for
    alias: Any = argument if isinstance(argument, TypeAliasType) else get_origin(argument)
    if isinstance(alias, TypeAliasType):
        return alias in expanded or _satisfies(
            unannotated(_given_value(alias, None if alias is argument else get_args(argument))),
            bound,
            expanded | {alias},
        )

    # every member of a union has to satisfy it, a literal is checked by its values
    match get_origin(argument):
        case typing.Union | types.UnionType:
            return all(_satisfies(member, bound, expanded) for member in get_args(argument))

        case typing.Literal:
            return all(_satisfies(type(member), bound, expanded) for member in get_args(argument))

        case _:
            pass

    match get_origin(bound):
        case typing.Union | types.UnionType:
            return any(_satisfies(argument, member, expanded) for member in get_args(bound))

        case _:
            pass

    target: Any = get_origin(argument) or argument
    limit: Any = get_origin(bound) or bound
    try:
        return annotated_member_subclass(target, limit)

    except TypeError:
        return True  # not a relation which can be decided on classes alone


def annotated_member_subclass(
    subclass: Any,  # noqa: ANN401 - `issubclass` tells what is not a class
    base: Any,  # noqa: ANN401 - `issubclass` tells what is not a class
    /,
) -> bool:
    # a bool is an int and a datetime a date to the language, and neither is to an
    # annotation - validation refuses them, so neither satisfies a bound, nor makes a
    # variant a subclass of another
    if (base is int and issubclass(subclass, bool)) or (
        base is date and issubclass(subclass, datetime)
    ):
        return False

    return issubclass(subclass, base)
