from collections.abc import Callable
from functools import partial
from inspect import iscoroutinefunction

import pytest

from haiway import Function, ValidationError, asynchronous, cache, retry, throttle


async def _doubled(value: int) -> int:
    return value * 2


def _halved(value: int) -> int:
    return value // 2


class _Holder:
    async def doubled(self, value: int) -> int:
        return value * 2


@pytest.mark.parametrize("function", [_doubled, _Holder().doubled])
def test_wrapper_of_coroutine_function_is_recognized(
    function: Callable[[int], object],
) -> None:
    assert iscoroutinefunction(Function(function))
    assert iscoroutinefunction(partial(Function(function), 1))


def test_wrapper_of_function_is_not_taken_for_asynchronous() -> None:
    assert not iscoroutinefunction(Function(_halved))


def test_wrapping_leaves_the_function_unmarked() -> None:
    Function(_doubled)
    assert not hasattr(_doubled, "_is_coroutine_marker")


@pytest.mark.asyncio
async def test_retry_repeats_failing_function() -> None:
    calls: list[int] = []

    async def failing_once(value: int) -> int:
        calls.append(value)
        if len(calls) == 1:
            raise ValueError("first")

        return value

    assert await retry(limit=2)(Function(failing_once))(4) == 4
    assert calls == [4, 4]


@pytest.mark.asyncio
async def test_cache_and_throttle_accept_function() -> None:
    assert await cache(limit=1)(Function(_doubled))(2) == 4
    assert await throttle(limit=1, period=1)(Function(_doubled))(2) == 4
    with pytest.raises(ValidationError):
        await cache(limit=1)(Function(_doubled))("wrong")  # ty: ignore[invalid-argument-type]


def test_asynchronous_refuses_coroutine_function() -> None:
    with pytest.raises(AssertionError):
        asynchronous(Function(_doubled))
