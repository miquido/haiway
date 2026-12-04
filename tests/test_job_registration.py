import math
from collections.abc import Mapping
from typing import Any

from pytest import mark, raises

from haiway import JobFunction, Jobs, State, ValidationError
from haiway.context.jobs.checks import MAXIMUM_TIME_LIMIT
from haiway.context.jobs.registration import JobsRegistry
from tests.job_helpers import Output, Request


class A(State):
    n: int


class B(State):
    m: int


class R(State):
    x: float


class Box[Value](State):
    value: Value


@Jobs.register(name="r")
async def named(argument: A) -> R:
    return R(x=argument.n)


@Jobs.register
async def process(argument: A) -> R:
    return R(x=argument.n)


@Jobs.register
async def boxed(argument: Box[int]) -> Box[str]:
    return Box(value=str(argument.value))


async def plain(argument: A) -> R:
    return R(x=argument.n)


def test_name_is_given() -> None:
    assert named.name == "r"


def test_name_defaults_to_function_name() -> None:
    assert process.name == "process"


def test_name_is_the_bare_name_of_a_nested_function() -> None:
    def outer() -> JobFunction[A, R]:
        @Jobs.register()
        async def inner(argument: A) -> R:
            return R(x=1)

        return inner

    assert outer().name == "inner"


def test_given_name_wins_over_function_name() -> None:
    @Jobs.register(name="r_other")
    async def other(argument: A) -> R:
        return R(x=1)

    assert other.name == "r_other"


def test_registered_job_is_a_job_function() -> None:
    assert isinstance(named, JobFunction)
    assert isinstance(process, JobFunction)


def test_registering_returns_the_job_found_in_the_registry() -> None:
    assert JobsRegistry.job("r") is named
    assert JobsRegistry.job("process") is process


def test_requesting_an_unregistered_job_raises() -> None:
    with raises(RuntimeError, match="unregistered"):
        JobsRegistry.job("never_registered")


def test_limits_give_the_time_limit_of_each_registered_job() -> None:
    @Jobs.register(name="limited", time_limit=12.5)
    async def limited(argument: A) -> R:
        return R(x=1)

    limits: Mapping[str, float] = JobsRegistry.limits()

    assert limits["limited"] == 12.5
    assert limits["process"] == 3600.0


def test_time_limit_defaults_to_an_hour() -> None:
    assert JobsRegistry.limits()["r"] == 3600.0


def test_integer_time_limit_is_kept_as_float() -> None:
    @Jobs.register(name="integer_limit", time_limit=7)
    async def limited(argument: A) -> R:
        return R(x=1)

    assert JobsRegistry.limits()["integer_limit"] == 7.0
    assert isinstance(JobsRegistry.limits()["integer_limit"], float)


@mark.parametrize(
    "time_limit",
    (0, -1, -0.5, math.nan, math.inf, -math.inf, True, MAXIMUM_TIME_LIMIT + 1),
)
def test_time_limit_out_of_range_is_refused(time_limit: Any) -> None:
    with raises(ValueError):
        Jobs.register(name="refused", time_limit=time_limit)(plain)


@mark.parametrize("retry_limit", (-1, True, False))
def test_retry_limit_out_of_range_is_refused(retry_limit: Any) -> None:
    with raises(ValueError):
        Jobs.register(name="refused", retry_limit=retry_limit)(plain)


@mark.parametrize(
    "retry_delay",
    (True, False, -1, -0.5, math.nan, math.inf, -math.inf, MAXIMUM_TIME_LIMIT + 1),
)
def test_retry_delay_out_of_range_is_refused(retry_delay: Any) -> None:
    with raises(ValueError):
        Jobs.register(name="refused", retry_delay=retry_delay)(plain)


def test_a_refused_registration_leaves_the_name_unregistered() -> None:
    with raises(ValueError):
        Jobs.register(name="refused_name", retry_limit=-1)(plain)

    assert "refused_name" not in JobsRegistry.limits()


@mark.asyncio
async def test_direct_call_runs_the_function() -> None:
    assert await named(A(n=2)) == R(x=2)


@mark.asyncio
async def test_direct_call_of_a_specialized_generic_argument() -> None:
    assert (await boxed(Box[int](value=3))).value == "3"


@mark.asyncio
@mark.parametrize("argument", (B(m=1), None, '{"n":1}', 1))
async def test_direct_call_with_wrong_argument_raises_validation_error(argument: Any) -> None:
    calling: Any = named

    with raises(ValidationError):
        await calling(argument)


def test_instantiation_of_jobs_is_forbidden() -> None:
    with raises(TypeError):
        Jobs()


def test_instantiation_of_the_registry_is_forbidden() -> None:
    with raises(RuntimeError):
        JobsRegistry()


def test_registering_a_taken_name_raises() -> None:
    @Jobs.register(name="registration_taken")
    async def first(request: Request) -> Output:
        return Output()

    with raises(ValueError, match="registration_taken"):

        @Jobs.register(name="registration_taken")
        async def second(request: Request) -> Output:
            return Output()

    assert JobsRegistry.job("registration_taken") is first
