from collections.abc import Callable, Collection, Coroutine, Mapping
from typing import Any, ClassVar, NoReturn, final

from haiway.attributes import Function, State
from haiway.utils.retrying import retry_catching_predicate, retry_delay_function

__all__ = (
    "JobFunction",
    "JobsRegistry",
)


@final
class JobFunction[Argument: State, Result: State](
    Function[[Argument], Coroutine[None, None, Result]]
):
    """
    A coroutine function registered with ``Jobs.register``.

    Calling it runs the function directly, in the current context, after validating the
    argument: nothing is stored and no retry or time limit applies. ``Jobs.spawn`` runs it
    as a job.

    The function takes exactly one positional parameter, annotated with a ``State`` class,
    and returns an instance of a ``State`` class.

    Attributes
    ----------
    name : str
        The registered name of the job.
    """

    def __init__(
        self,
        function: Callable[[Argument], Coroutine[None, None, Result]],
        /,
        *,
        name: str | None = None,
        time_limit: float = 3600.0,
        retry_limit: int = 0,
        retry_delay: Callable[[int, Exception], float] | float | int | None = None,
        retry_catching: Callable[[Exception], bool] | type[Exception] = Exception,
    ) -> None:
        super().__init__(function)
        assert len(self._positional_arguments) == 1  # nosec: B101
        assert self._variadic_positional_arguments is None  # nosec: B101
        assert not self._keyword_arguments  # nosec: B101
        assert not self._aliased_keyword_arguments  # nosec: B101
        assert not self._variadic_keyword_arguments  # nosec: B101
        assert issubclass(self._return_annotation, State)  # nosec: B101
        self.name: str = name if name is not None else function.__name__
        assert self.name  # nosec: B101
        self._time_limit: float = float(time_limit)
        self._retry_limit: int = retry_limit
        self._retry_delay: Callable[[int, Exception], float] = retry_delay_function(retry_delay)
        self._retry_catching: Callable[[Exception], bool] = retry_catching_predicate(retry_catching)
        self._argument: type[Argument] = self._positional_arguments[0].spec
        self._result: type[Result] = self._return_annotation  # pyright: ignore[reportAttributeAccessIssue]


@final
class JobsRegistry:
    _registry: ClassVar[Mapping[str, JobFunction[Any, Any]]] = {}

    @classmethod
    def registerd(cls) -> Collection[str]:
        return cls._registry.keys()

    @classmethod
    def job(
        cls,
        name: str,
    ) -> JobFunction[Any, Any]:
        job: JobFunction[Any, Any] | None = cls._registry.get(name)
        if job is None:
            raise RuntimeError(f"Requested unregistered Job: {name}")

        return job

    @classmethod
    def _registering[Argument: State, Result: State](
        cls,
        job: JobFunction[Argument, Result],
    ) -> JobFunction[Argument, Result]:
        # we are presenting it as immutable, it is the only place we mutate it
        cls._registry[job.name] = job  # pyright: ignore[reportIndexIssue]
        return job

    def __init__(self) -> NoReturn:
        raise RuntimeError("JobsRegistry instantiation is forbidden")
