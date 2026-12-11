import math
from collections.abc import Mapping
from typing import Annotated, Any

from pytest import mark, raises

from haiway import JobFunction, Jobs, State, ValidationError, Validator, Verifier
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


type _BoxOf[T] = Box[T]


@mark.asyncio
async def test_direct_call_of_a_job_declared_with_a_generic_alias() -> None:
    @Jobs.register(name="aliased_job")
    async def aliased(argument: _BoxOf[int]) -> _BoxOf[str]:
        return Box(value=str(argument.value))

    calling: Any = aliased

    assert (await aliased(Box[int](value=3))).value == "3"
    with raises(ValidationError):
        await calling(Box[str](value="3"))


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


def _non_negative(result: R) -> R:
    if result.x < 0:
        raise ValueError("negative")

    return result


def _incremented(argument: Any) -> Any:
    return A(n=argument.n + 1) if isinstance(argument, A) else argument


@Jobs.register(name="annotated_job")
async def annotated(
    argument: Annotated[A, Validator(_incremented)],
) -> Annotated[R, Verifier(_non_negative)]:
    return R(x=argument.n)


def test_annotated_argument_and_result_register() -> None:
    assert JobsRegistry.job("annotated_job") is annotated
    assert annotated._argument is A  # pyright: ignore[reportPrivateUsage]
    assert annotated._result is R  # pyright: ignore[reportPrivateUsage]


@mark.asyncio
async def test_annotated_job_applies_validators_on_direct_call() -> None:
    assert await annotated(A(n=1)) == R(x=2)
    with raises(ValidationError):
        await annotated(A(n=-5))  # refused by the verifier of the result

    with raises(ValidationError):
        await annotated(R(x=1))  # pyright: ignore[reportArgumentType]  # refused as an argument


type _ArgumentOf = Annotated[A, Validator(_incremented)]
type _ResultOf = Annotated[R, Verifier(_non_negative)]
type _PlainResultOf = R


@Jobs.register(name="annotated_alias_job")
async def annotated_alias(argument: _ArgumentOf) -> _ResultOf:
    return R(x=argument.n)


@Jobs.register(name="plain_alias_job")
async def plain_alias(argument: A) -> _PlainResultOf:
    return R(x=argument.n)


def test_aliases_of_annotated_argument_and_result_register() -> None:
    assert annotated_alias._argument is A  # pyright: ignore[reportPrivateUsage]
    assert annotated_alias._result is R  # pyright: ignore[reportPrivateUsage]
    assert plain_alias._result is R  # pyright: ignore[reportPrivateUsage]
    assert plain_alias.attribute_annotations("return") == ()


@mark.asyncio
async def test_alias_of_annotated_result_is_validated() -> None:
    assert await annotated_alias(A(n=1)) == R(x=2)
    with raises(ValidationError):
        await annotated_alias(A(n=-5))


def test_generic_state_result_keeps_its_specialization() -> None:
    assert boxed._argument is Box[int]  # pyright: ignore[reportPrivateUsage]
    assert boxed._result is Box[str]  # pyright: ignore[reportPrivateUsage]


def test_empty_name_is_refused() -> None:
    with raises(ValueError, match="name"):
        Jobs.register(name="")(plain)
