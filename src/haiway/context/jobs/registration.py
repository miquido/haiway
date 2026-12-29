from collections.abc import Callable, Coroutine, Mapping, MutableMapping
from typing import Any, ClassVar, NoReturn, final, get_type_hints

from haiway.attributes import Function, State
from haiway.attributes.annotations import (
    AliasAttribute,
    AttributeAnnotation,
    ObjectAttribute,
    ValidableAttribute,
    resolve_annotation_attribute,
)
from haiway.attributes.validation import ValidationError
from haiway.context.jobs.checks import check_retry_delay, check_time_limit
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
    and returns an instance of a ``State`` class. Both can be annotated with
    ``Annotated[State, ...]`` instead - also as a type alias of one - and its validators
    and verifiers are applied to the argument and to the result.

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
        # a positional or keyword parameter is listed as a keyword argument as well
        assert all(  # nosec: B101
            argument is self._positional_arguments[0]
            for argument in (
                *self._keyword_arguments.values(),
                *self._aliased_keyword_arguments.values(),
            )
        )
        assert not self._variadic_keyword_arguments  # nosec: B101
        # a function or a method - anything else is refused by `Function`
        self.name: str = name if name is not None else function.__name__  # ty: ignore[missing-attribute]
        if not self.name:
            raise ValueError("Job name has to be a non-empty string")

        check_time_limit(self.name, time_limit)

        if isinstance(retry_limit, bool) or retry_limit < 0:
            raise ValueError(f"Job retry_limit has to be at least 0: {retry_limit!r}")

        self._time_limit: float = float(time_limit)
        self._retry_limit: int = retry_limit
        self._retry_delay: Callable[[int, Exception], float] = retry_delay_function(retry_delay)
        if isinstance(retry_delay, float | int):
            check_retry_delay(retry_delay)  # the delay of a callable is checked when it is used

        self._retry_catching: Callable[[Exception], bool] = retry_catching_predicate(retry_catching)
        self._argument: type[Argument] = _state_type(self._positional_arguments[0].annotation)
        # an Annotated result is validated by the function, a plain one is not - both
        # are described the same way, by the annotation of the return
        self._result: type[Result] = _state_type(
            self._result_attribute.annotation
            if self._result_attribute is not None
            else resolve_annotation_attribute(
                get_type_hints(function, include_extras=True).get("return"),
                module=function.__module__,
                resolved_parameters={},
            )
        )

    def _validated_argument(
        self,
        argument: Argument,
        /,
    ) -> Argument:
        # before the validators of the annotation, which may convert any value into the
        # class of the argument
        if not isinstance(argument, self._argument):
            ValidationError.report(
                f".{self._positional_arguments[0].name}",
                TypeError(
                    f"Job {self.name} takes {self._argument.__qualname__},"
                    f" not {type(argument).__qualname__}"
                ),
            )

        (validated,), _ = self.validate_arguments(argument)
        return validated  # ty: ignore[unsound-return] - the class was checked above

    async def _run_validated(
        self,
        argument: Argument,
        /,
    ) -> Result:
        return await self._invoke(argument)


def _state_type(annotation: AttributeAnnotation, /) -> Any:  # noqa: ANN401 - what the annotation tells, typed by its use
    while True:  # validators, verifiers and type aliases wrap it
        if isinstance(annotation, ValidableAttribute):
            annotation = annotation.attribute

        elif isinstance(annotation, AliasAttribute) and annotation.is_resolved:
            annotation = annotation.resolved

        else:
            break

    assert isinstance(annotation, ObjectAttribute)  # nosec: B101
    assert issubclass(annotation.base, State)  # nosec: B101
    return annotation.base


@final
class JobsRegistry:
    _registry: ClassVar[MutableMapping[str, JobFunction[Any, Any]]] = {}

    @classmethod
    def limits(cls) -> Mapping[str, float]:
        # the time limit of each registered job by its name, as claims take them
        return {name: job._time_limit for name, job in cls._registry.items()}  # noqa: SLF001

    @classmethod
    def registered(
        cls,
        job: JobFunction[Any, Any],
    ) -> bool:
        # the very job registered under its name, not another one of the same name
        return cls._registry.get(job.name) is job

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
        if job.name in cls._registry:
            raise ValueError(f"Job {job.name!r} is already registered")

        # the only place it is mutated, everything else only reads it
        cls._registry[job.name] = job
        return job

    def __init__(self) -> NoReturn:
        raise RuntimeError("JobsRegistry instantiation is forbidden")
