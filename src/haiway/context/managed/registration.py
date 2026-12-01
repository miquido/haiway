import inspect
import json
from collections.abc import Callable, Coroutine, Iterable, Mapping
from typing import Any, Never, cast, final
from uuid import UUID, uuid4

from haiway.attributes import State
from haiway.context.managed.types import require_delay
from haiway.types.frozen import refuse_assignment, refuse_deletion, same_copy, same_deepcopy
from haiway.utils.retrying import retry_catching_predicate, retry_delay_function

__all__ = (
    "RegisteredTask",
    "RegisteredTaskCall",
    "managed_task",
    "registered_tasks_by_name",
    "reject_unstorable",
)


@final
class _Construction:
    __slots__ = ()


_CONSTRUCTION: _Construction = _Construction()


@final
class RegisteredTaskCall[Result: State | None]:
    """
    A registered task bound to its encoded argument, ready to be spawned.

    Created only by ``RegisteredTask.__call__``, so the argument of every call has passed
    its checks.
    """

    __slots__ = (
        "_argument",
        "_name",
        "_registration",
        "_result",
    )

    def __init__(
        self,
        construction: _Construction,
        /,
        *,
        name: str,
        argument: str,
        result: type[Result],
        registration: UUID,
    ) -> None:
        if construction is not _CONSTRUCTION:
            raise TypeError("RegisteredTaskCall is created by calling a registered task")

        self._name: str
        object.__setattr__(self, "_name", name)
        self._argument: str
        object.__setattr__(self, "_argument", argument)
        self._result: type[Result]
        object.__setattr__(self, "_result", result)
        self._registration: UUID
        object.__setattr__(self, "_registration", registration)

    @property
    def name(self) -> str:
        """The registered name."""
        return self._name

    @property
    def argument(self) -> str:
        """The JSON of the argument, checked by ``RegisteredTask.__call__``."""
        return self._argument

    @property
    def result(self) -> type[Result]:
        """The result class of the registered task, ``NoneType`` for ``None``."""
        return self._result

    @property
    def registration(self) -> UUID:
        """The registration of the ``RegisteredTask`` this call was made of."""
        return self._registration

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion
    __copy__ = same_copy
    __deepcopy__ = same_deepcopy


@final
class RegisteredTask[Argument: State, Result: State | None]:
    """
    A coroutine function registered with ``managed_task``.

    Applying ``managed_task`` is the only way to create one.
    """

    __slots__ = (
        "_bind",
        "_encode",
        "_name",
        "_registration",
        "_result",
        "_retry_catching",
        "_retry_delay",
        "_retry_limit",
    )

    def __init__(
        self,
        construction: _Construction,
        /,
        *,
        name: str,
        retry_limit: int,
        retry_delay: Callable[[int, Exception], float],
        retry_catching: Callable[[Exception], bool],
        result: type[Result],
        registration: UUID,
        encode: Callable[[State], str],
        bind: Callable[[str], Callable[[], Coroutine[None, None, Result]]],
    ) -> None:
        if construction is not _CONSTRUCTION:
            raise TypeError("RegisteredTask is created by applying managed_task")

        # none of these mentions `Argument`, which keeps it contravariant
        self._name: str
        object.__setattr__(self, "_name", name)
        self._retry_limit: int
        object.__setattr__(self, "_retry_limit", retry_limit)
        self._retry_delay: Callable[[int, Exception], float]
        object.__setattr__(self, "_retry_delay", retry_delay)
        self._retry_catching: Callable[[Exception], bool]
        object.__setattr__(self, "_retry_catching", retry_catching)
        self._result: type[Result]
        object.__setattr__(self, "_result", result)
        self._registration: UUID
        object.__setattr__(self, "_registration", registration)
        self._encode: Callable[[State], str]
        object.__setattr__(self, "_encode", encode)
        self._bind: Callable[[str], Callable[[], Coroutine[None, None, Result]]]
        object.__setattr__(self, "_bind", bind)

    @property
    def name(self) -> str:
        """The registered name."""
        return self._name

    @property
    def retry_limit(self) -> int:
        """The number of retries after the first attempt."""
        return self._retry_limit

    @property
    def retry_delay(self) -> Callable[[int, Exception], float]:
        """Seconds before a retry from its number and the failure, 0 for none."""
        return self._retry_delay

    @property
    def retry_catching(self) -> Callable[[Exception], bool]:
        """Whether a failure is retried."""
        return self._retry_catching

    @property
    def result(self) -> type[Result]:
        """The annotated return class, ``NoneType`` for ``None``."""
        return self._result

    @property
    def registration(self) -> UUID:
        """The identifier drawn when ``managed_task`` was applied."""
        return self._registration

    def __call__(
        self,
        argument: Argument,
        /,
    ) -> RegisteredTaskCall[Result]:
        """
        Bind the task to an argument.

        Parameters
        ----------
        argument : Argument
            The argument of the task, encoded with ``to_json`` and decoded back to check it.

        Returns
        -------
        RegisteredTaskCall[Result]
            The call holding the registered name, the encoded argument, the result class
            and the registration.

        Raises
        ------
        TypeError
            When ``argument`` is not an instance of the parameter's class.
        ValueError
            When ``argument`` fails to encode or to decode back.
        """
        return RegisteredTaskCall(
            _CONSTRUCTION,
            name=self._name,
            argument=self._encode(argument),
            result=self._result,
            registration=self._registration,
        )

    def bind(
        self,
        argument: str,
        /,
    ) -> Callable[[], Coroutine[None, None, Result]]:
        """
        Decode a stored argument and bind the function to it.

        Parameters
        ----------
        argument : str
            The stored JSON of the argument. Keys the parameter's class does not define
            are skipped.

        Returns
        -------
        Callable[[], Coroutine[None, None, Result]]
            The function with its argument, to be called for each attempt.

        Raises
        ------
        ValueError
            When decoding fails.
        """
        return self._bind(argument)

    __setattr__ = refuse_assignment
    __delattr__ = refuse_deletion
    __copy__ = same_copy
    __deepcopy__ = same_deepcopy


def reject_unstorable(
    text: str,
    /,
) -> None:
    # what every store refuses: U+0000 and a surrogate with no pair. Checks the decoded
    # strings, not the text, so the six characters backslash-u-0-0-0-0 stay valid
    pending: list[Any] = [json.loads(text)]
    while pending:
        element: Any = pending.pop()
        if isinstance(element, str):
            if "\x00" in element:
                raise ValueError("A string holding U+0000 is not accepted")

            try:
                element.encode("utf-8")

            except UnicodeEncodeError:
                raise ValueError("A string holding an unpaired surrogate is not accepted") from None

        elif isinstance(element, dict):
            pending.extend(cast(dict[Any, Any], element).keys())
            pending.extend(cast(dict[Any, Any], element).values())

        elif isinstance(element, list):
            pending.extend(cast(list[Any], element))


def registered_tasks_by_name(
    tasks: Iterable[RegisteredTask[Never, State | None]],
    /,
) -> Mapping[str, RegisteredTask[Never, State | None]]:
    by_name: dict[str, RegisteredTask[Never, State | None]] = {}
    for task in tasks:
        if task.name in by_name:
            raise ValueError(f"A task store lists more than one task named '{task.name}'")

        by_name[task.name] = task

    return by_name


def _check_retry(
    limit: int,
    delay: Callable[[int, Exception], float] | float | int | None,
) -> None:
    if limit < 0:
        raise ValueError(f"managed_task retry_limit must be at least 0: {limit}")

    if isinstance(delay, float | int):
        require_delay(delay, name="retry_delay", owner="managed_task")


def managed_task[Argument: State, Result: State | None](
    *,
    name: str | None = None,
    retry_limit: int = 0,
    retry_delay: Callable[[int, Exception], float] | float | int | None = None,
    retry_catching: Callable[[Exception], bool] | type[Exception] = Exception,
) -> Callable[
    [Callable[[Argument], Coroutine[None, None, Result]]],
    RegisteredTask[Argument, Result],
]:
    """
    Register a coroutine function as a managed task.

    The function takes exactly one positional parameter without a default, annotated with
    a ``State`` class, and returns a ``State`` class or ``None``. Its argument and result
    are stored as JSON.

    The registered name is ``name``, or else the ``__name__`` of the function, read once
    when the decorator is applied - never its qualified name or a module path. Renaming
    the function therefore changes its registered name, so stored tasks of the old name
    have an unlisted name in every runtime of the new code: they wait in a runtime with
    ``unsupported="leave"`` and are failed by one with ``unsupported="fail"``. An explicit
    ``name`` keeps the identity stable across renames and moves. Two functions of one
    ``__name__`` in one runtime are rejected, and across runtimes sharing one store they
    share one registered name.

    Parameters
    ----------
    name : str | None, default=None
        The registered name. When absent, the ``__name__`` of the function.
    retry_limit : int, default=0
        Number of retries after the first attempt, the task runs at most
        ``retry_limit + 1`` times. By default a task is not retried.
    retry_delay : Callable[[int, Exception], float] | float | int | None, default=None
        Seconds before a retry, as the ``delay`` of ``retry``. A number is fixed for every
        retry, a callable receives the retry number, starting at 1, and the failure of the
        attempt, ``None`` retries at once. A time limit which elapsed is given as
        ``TaskTimeLimitExceeded`` and an interruption as ``TaskInterrupted``. When it raises or
        returns a delay which is not finite or is negative, the task is not retried.
    retry_catching : Callable[[Exception], bool] | type[Exception], default=Exception
        Predicate or exception type deciding whether a failure is retried, as the
        ``catching`` of ``retry``. It is given the exception the function raised, a
        ``TaskTimeLimitExceeded`` for a time limit and a ``TaskInterrupted`` for an
        interruption. When it raises, the task is not retried. A cancel is never retried.

    Returns
    -------
    Callable[[Callable[[Argument], Coroutine[None, None, Result]]], RegisteredTask]
        The decorator returning the ``RegisteredTask``, which gets a new registration
        each time it is applied.

    Raises
    ------
    ValueError
        When ``name`` is given and empty, when it is absent and the ``__name__`` of the
        function is empty, when ``retry_limit`` is below 0, or when ``retry_delay`` is a number
        which is not finite or is below 0.
    TypeError
        When applied to a function which does not take exactly one positional ``State``
        parameter without a default, does not return a ``State`` class or ``None``, or when
        ``name`` is absent and the function has no ``__name__`` of type ``str``.
    """
    if name is not None and not name:
        raise ValueError("managed_task name must not be empty")

    _check_retry(retry_limit, retry_delay)
    delay_function: Callable[[int, Exception], float] = retry_delay_function(retry_delay)
    catching_predicate: Callable[[Exception], bool] = retry_catching_predicate(retry_catching)

    def register(
        function: Callable[[Argument], Coroutine[None, None, Result]],
        /,
    ) -> RegisteredTask[Argument, Result]:
        registered_name: str
        if name is not None:
            registered_name = name

        else:
            function_name: object = getattr(function, "__name__", None)
            if not isinstance(function_name, str):
                raise TypeError(
                    "managed_task needs a name, the function has no __name__ of type str"
                )

            if not function_name:
                raise ValueError("managed_task needs a name, the function __name__ is empty")

            registered_name = function_name

        # the classes were read from the signature, which the annotations of `function` mirror
        argument_class: type[Argument] = cast(type[Argument], _argument_class(function))
        result_class: type[Result] = cast(type[Result], _result_class(function))

        def encode(argument: State, /) -> str:
            if not isinstance(argument, argument_class):
                raise TypeError(
                    f"Argument of '{registered_name}' has to be {argument_class.__qualname__},"
                    f" not {type(argument).__qualname__}"
                )

            text: str = argument.to_json()
            # the argument has to survive the round trip the task depends on
            argument_class.from_json(text)
            reject_unstorable(text)
            return text

        def bind(argument: str, /) -> Callable[[], Coroutine[None, None, Result]]:
            decoded: Argument = argument_class.from_json(argument, ignore_extra=True)

            async def run() -> Result:
                return await function(decoded)

            return run

        return RegisteredTask(
            _CONSTRUCTION,
            name=registered_name,
            retry_limit=retry_limit,
            retry_delay=delay_function,
            retry_catching=catching_predicate,
            result=result_class,
            registration=uuid4(),
            encode=encode,
            bind=bind,
        )

    return register


def _signature(
    function: Callable[..., Any],
    /,
) -> inspect.Signature:
    try:
        return inspect.signature(function, eval_str=True)

    except Exception as exc:
        raise TypeError("managed_task could not read the signature of the function") from exc


def _argument_class(
    function: Callable[..., Any],
    /,
) -> type[State]:
    parameters: list[inspect.Parameter] = list(_signature(function).parameters.values())
    if len(parameters) != 1:
        raise TypeError("A managed task takes exactly one parameter")

    parameter: inspect.Parameter = parameters[0]
    if parameter.kind not in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise TypeError("The parameter of a managed task has to be positional")

    if parameter.default is not inspect.Parameter.empty:
        raise TypeError("The parameter of a managed task must not have a default")

    annotation: Any = parameter.annotation
    if not (isinstance(annotation, type) and issubclass(annotation, State)):
        raise TypeError("The parameter of a managed task has to be annotated with a State class")

    return annotation


def _result_class(
    function: Callable[..., Any],
    /,
) -> type[State] | type[None]:
    annotation: Any = _signature(function).return_annotation
    if annotation is None or annotation is type(None):
        return type(None)

    if isinstance(annotation, type) and issubclass(annotation, State):
        return annotation

    raise TypeError("A managed task has to return a State class or None")
