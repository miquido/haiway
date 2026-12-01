from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Never

from haiway import State
from haiway.context.managed import (
    ManagedTask,
    ManagedTasks,
    RegisteredTask,
    RegisteredTaskCall,
    TaskResult,
    managed_task,
)


class Argument(State):
    n: int


class Result(State):
    x: int


@managed_task()
async def returning(argument: Argument) -> Result:
    return Result(x=argument.n)


@managed_task()
async def returning_none(argument: Argument) -> None:
    return None


def accept_tasks(tasks: Iterable[RegisteredTask[Never, State | None]]) -> int:
    return sum(1 for _ in tasks)


def accept_result(result: TaskResult[State | None]) -> TaskResult[State | None]:
    return result


def accept_content(result: TaskResult[State | None]) -> object:
    return result.content


def accept_call(call: RegisteredTaskCall[State | None]) -> RegisteredTaskCall[State | None]:
    return call


def narrow_result(result: TaskResult[State | None]) -> TaskResult[Result]:
    # negative control: pyright has to report this narrowing, and the ignore comment
    # itself is an error (reportUnnecessaryTypeIgnoreComment) once it no longer does
    return result  # pyright: ignore[reportReturnType]


def narrow_task(
    task: RegisteredTask[Never, State | None],
) -> RegisteredTask[Argument, Result]:
    # negative control: a task of any argument is not a task of this argument
    return task  # pyright: ignore[reportReturnType]


def test_registered_tasks_assignable_to_listed_tasks() -> None:
    assert accept_tasks((returning, returning_none)) == 2


def test_task_call_widens() -> None:
    call: RegisteredTaskCall[Result] = returning(Argument(n=1))
    assert accept_call(call).name == "returning"
    assert accept_call(returning_none(Argument(n=1))).name == "returning_none"


def test_result_widens() -> None:
    finished: datetime = datetime(2026, 1, 1, tzinfo=UTC)
    completed: TaskResult[Result] = TaskResult(finished=finished, content=Result(x=1))
    optional: TaskResult[Result | None] = completed
    widened: TaskResult[State | None] = completed
    assert optional == completed
    assert accept_result(widened) == completed
    assert accept_content(completed) == Result(x=1)
    assert accept_content(TaskResult(finished=finished, content=None)) is None


def accept_handle(handle: ManagedTask[State | None]) -> ManagedTask[State | None]:
    return handle


def narrow_handle(handle: ManagedTask[State | None]) -> ManagedTask[Result]:
    # negative control: a handle of any result is not a handle of this result
    return handle  # pyright: ignore[reportReturnType]


async def spawn_gives_the_result_of_the_task() -> ManagedTask[Result]:
    return await ManagedTasks.spawn(returning(Argument(n=1)))


async def spawned_handles_widen() -> ManagedTask[State | None]:
    return accept_handle(await ManagedTasks.spawn(returning(Argument(n=1))))


async def spawned_handle_of_none_widens() -> ManagedTask[State | None]:
    return accept_handle(await ManagedTasks.spawn(returning_none(Argument(n=1))))
