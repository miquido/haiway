from collections.abc import Iterable
from typing import Never

from haiway import State
from haiway.context.jobs import (
    Job,
    Jobs,
    RegisteredJob,
)


class Argument(State):
    n: int


class Result(State):
    x: int


@Jobs.register()
async def returning(argument: Argument) -> Result:
    return Result(x=argument.n)


@Jobs.register()
async def returning_none(argument: Argument) -> None:
    return None


def accept_jobs(jobs: Iterable[RegisteredJob[Never, State | None]]) -> int:
    return sum(1 for _ in jobs)


def accept_job(
    job: RegisteredJob[Argument, State | None],
) -> RegisteredJob[Argument, State | None]:
    return job


def narrow_job(
    job: RegisteredJob[Never, State | None],
) -> RegisteredJob[Argument, Result]:
    # negative control: a job of any argument is not a job of this argument
    return job  # pyright: ignore[reportReturnType]


def test_registered_jobs_assignable_to_listed_jobs() -> None:
    assert accept_jobs((returning, returning_none)) == 2


def test_registered_job_widens() -> None:
    assert accept_job(returning).name == "returning"
    assert accept_job(returning_none).name == "returning_none"


def accept_handle(handle: Job[State | None]) -> Job[State | None]:
    return handle


def narrow_handle(handle: Job[State | None]) -> Job[Result]:
    # negative control: a handle of any result is not a handle of this result
    return handle  # pyright: ignore[reportReturnType]


async def spawn_gives_the_result_of_the_job() -> Job[Result]:
    return await Jobs.spawn(returning, Argument(n=1))


async def spawned_handles_widen() -> Job[State | None]:
    return accept_handle(await Jobs.spawn(returning, Argument(n=1)))


async def spawned_handle_of_none_widens() -> Job[State | None]:
    return accept_handle(await Jobs.spawn(returning_none, Argument(n=1)))


async def outcome_gives_the_result_of_the_job() -> Result:
    return await (await Jobs.spawn(returning, Argument(n=1))).outcome()


async def outcome_of_none_gives_none() -> None:
    return await (await Jobs.spawn(returning_none, Argument(n=1))).outcome()
