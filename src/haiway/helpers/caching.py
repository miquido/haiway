from collections import OrderedDict
from collections.abc import Callable, Coroutine, Hashable
from functools import update_wrapper
from inspect import markcoroutinefunction
from time import monotonic
from typing import NamedTuple, Protocol, overload

from haiway.context.access import ctx
from haiway.context.tasks import ScopeTaskGroup
from haiway.helpers._callables import is_asynchronous

__all__ = (
    "CacheClear",
    "CacheMakeKey",
    "CacheRead",
    "CacheWrite",
    "cache",
    "cache_externally",
)


class CacheMakeKey[**Args, Key](Protocol):
    """
    Protocol for generating cache keys from function arguments.

    Implementations of this protocol are responsible for creating a unique key
    based on the arguments passed to a function, which can then be used for
    cache lookups.

    The key must be consistent for the same set of arguments, and different
    for different sets of arguments that should be cached separately.
    """

    def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Key: ...


class CacheRead[Key, Value](Protocol):
    """
    Protocol for reading values from a cache.

    Implementations of this protocol are responsible for retrieving cached values
    based on a key. If the key is not present in the cache, None should be returned.

    This is designed as an asynchronous operation to support remote caches where
    retrieval might involve network operations.
    """

    async def __call__(
        self,
        key: Key,
    ) -> Value | None: ...


class CacheWrite[Key, Value](Protocol):
    """
    Protocol for writing values to a cache.

    Implementations of this protocol are responsible for storing values in a cache
    using the specified key. Any existing value with the same key should be overwritten.

    This is designed as an asynchronous operation to support remote caches where
    writing might involve network operations.
    """

    async def __call__(
        self,
        key: Key,
        value: Value,
    ) -> None: ...


class CacheClear[Key](Protocol):
    """
    Protocol for clearing values from a cache.

    Implementations of this protocol are responsible for clearing cached values
    based on a key. If the key is not provided clear the whole cache.

    This is designed as an asynchronous operation to support remote caches where
    retrieval might involve network operations.
    """

    async def __call__(
        self,
        key: Key | None,
    ) -> None: ...


class Cached[**Args, Result](Protocol):
    async def clear_cache(self) -> None: ...

    async def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result: ...


class CachedExternally[**Args, Result, Key: Hashable](Protocol):
    async def clear_cache(
        self,
        key: Key | None = None,
    ) -> None: ...

    async def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result: ...


@overload
def cache[**Args, Result](
    function: Callable[Args, Coroutine[None, None, Result]],
    /,
) -> Cached[Args, Result]: ...


@overload
def cache[**Args, Result](
    *,
    limit: int | None = None,
    expiration: float | None = None,
) -> Callable[[Callable[Args, Coroutine[None, None, Result]]], Cached[Args, Result]]: ...


def cache[**Args, Result](
    function: Callable[Args, Coroutine[None, None, Result]] | None = None,
    *,
    limit: int | None = None,
    expiration: float | None = None,
) -> (
    Callable[[Callable[Args, Coroutine[None, None, Result]]], Cached[Args, Result]]
    | Cached[Args, Result]
):
    """
    Memoize coroutine results using an in-memory LRU cache.

    The decorator must wrap an `async def` function. When used without arguments
    (``@cache``) the wrapped coroutine is cached in-process with an LRU store whose
    default size is one entry. Providing configuration arguments returns a decorator
    that can be applied later and enables custom cache behaviour in-process.
    For external caches that rely on custom read/write logic, use ``cache_externally``.

    Parameters
    ----------
    function : Callable[Args, Coroutine[None, None, Result]] | None
        Coroutine function to memoize when ``cache`` is used directly as ``@cache``.
        Omit this parameter when supplying configuration options so that ``cache``
        returns a decorator.
    limit : int | None
        Maximum number of entries kept by the in-memory cache. Defaults to ``1``.
    expiration : float | None
        Monotonic seconds after which an in-memory entry is considered stale and recomputed.
        ``None`` (the default) disables time-based eviction.

    Returns
    -------
    Callable[[Callable[Args, Coroutine[None, None, Result]]], Cached[Args, Result]]
        When used with configuration arguments, returns a decorator that will memoize
        the target coroutine. When ``function`` is supplied positionally, the memoized
        coroutine is returned immediately.

    Notes
    -----
    - Only coroutine functions are supported; synchronous functions will trigger an assertion.
    - The default cache keeps state per decorated function and is safe to share between
      event loops running within different threads, without locking.
    - Concurrent calls missing the same entry are not merged - each runs the function and
      the last one to complete is kept.
    - For custom cache backends (e.g., Redis), use :func:`cache_externally`.

    Examples
    --------
    Simple usage as a decorator:

    >>> @cache
    ... async def my_function(x: int) -> int:
    ...     print("Function called")
    ...     return x * 2
    >>> await my_function(5)
    Function called
    10
    >>> await my_function(5)  # Cache hit, function body not executed
    10

    With configuration parameters:

    >>> @cache(limit=10, expiration=60.0)
    ... async def my_function(x: int) -> int:
    ...     return x * 2

    For custom external caches, see the :func:`cache_externally` example below.
    """

    def _wrap(
        function: Callable[Args, Coroutine[None, None, Result]],
    ) -> Cached[Args, Result]:
        assert is_asynchronous(function), "Cache requires an async function"  # nosec: B101
        cached = _LocalCache(
            function,
            limit=limit if limit is not None else 1,
            expiration=expiration,
        )
        # called it returns a coroutine - kept recognizable as a coroutine function, which
        # is what decorators wrapping it, `retry` or `throttle` among them, tell it by
        markcoroutinefunction(cached)
        return cached

    if function is not None:
        return _wrap(function)

    else:
        return _wrap


class _CacheEntry[Entry](NamedTuple):
    value: Entry
    expire: float | None


def _default_make_key[**Args](
    *args: Args.args,
    **kwargs: Args.kwargs,
) -> Hashable:
    # the types are a part of the key - `1`, `1.0` and `True` are equal, yet each is
    # cached on its own
    return (
        args,
        tuple(kwargs.items()),
        tuple(type(argument) for argument in args),
        tuple(type(argument) for argument in kwargs.values()),
    )


class _LocalCache[**Args, Result]:
    def __init__(
        self,
        function: Callable[Args, Coroutine[None, None, Result]],
        /,
        limit: int,
        expiration: float | None,
    ) -> None:
        # before anything is set here - it copies the attributes of the function, which may be
        # another cache, whose state would replace the one of this
        update_wrapper(self, function)
        # the only method an attribute of the function could hide - others are read from the class
        self.__dict__.pop("clear_cache", None)
        self._function: Callable[Args, Coroutine[None, None, Result]] = function
        self._cached: OrderedDict[Hashable, _CacheEntry[Result]] = OrderedDict()
        self._limit: int = limit

        if expiration is not None:

            def next_expire_time() -> float | None:
                return monotonic() + expiration

        else:

            def next_expire_time() -> float | None:
                return None

        self._next_expire_time: Callable[[], float | None] = next_expire_time

    def __get__(
        self,
        instance: object | None,
        owner: type | None = None,
        /,
    ) -> Callable[Args, Coroutine[None, None, Result]]:
        assert instance is None, "cache does not work for classes"  # nosec: B101
        return self

    async def clear_cache(self) -> None:
        self._cached.clear()

    async def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result:
        key: Hashable = _default_make_key(
            *args,
            **kwargs,
        )

        # calls may come from event loops running within different threads - each
        # operation on the store is atomic by itself, while an entry looked up a moment
        # ago may be gone by the next one, which is tolerated instead of locking
        entry: _CacheEntry[Result] | None = self._cached.get(key)
        if entry is not None:
            expire: float | None = entry[1]
            if expire is not None and expire < monotonic():
                self._cached.pop(key, None)  # continue the same way as if empty

            else:
                try:
                    self._cached.move_to_end(key)

                except KeyError:
                    pass  # evicted meanwhile, the value is still valid

                return entry[0]

        result: Result = await self._function(*args, **kwargs)
        self._cached[key] = _CacheEntry(
            value=result,
            expire=self._next_expire_time(),
        )
        try:
            self._cached.move_to_end(key)

        except KeyError:
            pass  # evicted meanwhile

        while len(self._cached) > self._limit:
            # keep the size limit
            try:
                self._cached.popitem(last=False)

            except KeyError:
                break  # emptied meanwhile

        return result


def cache_externally[**Args, Result, Key: Hashable](
    *,
    make_key: CacheMakeKey[Args, Key],
    read: CacheRead[Key, Result],
    write: CacheWrite[Key, Result],
    clear: CacheClear[Key] | None = None,
) -> Callable[[Callable[Args, Coroutine[None, None, Result]]], CachedExternally[Args, Result, Key]]:
    """
    Memoize coroutine results using a caller-supplied cache backend.

    Provide async callables that implement your cache behaviour. The decorator returns
    a wrapper that preserves the original coroutine signature, reads through the backend
    before executing, and schedules writes via ``ctx.spawn`` to avoid blocking callers -
    except where scoped tasks can't be spawned, see Notes.

    Parameters
    ----------
    make_key : CacheMakeKey[Args, Key]
        Callable that converts invocation arguments into a hashable key understood by the backend.
    read : CacheRead[Key, Result]
        Async callable that fetches cached values. Return ``None`` to signal a miss.
    write : CacheWrite[Key, Result]
        Async callable that persists values. Invoked in the background via ``ctx.spawn`` after the
        coroutine body resolves, or awaited before returning where spawning is refused.
    clear : CacheClear[Key] | None
        Optional async callable invoked by ``clear_cache`` to evict entries. Omit to disable
        invalidation.

    Returns
    -------
    Callable[[Callable[Args, Coroutine[None, None, Result]]], CachedExternally[Args, Result, Key]]
        Decorator that wraps coroutine functions with external cache integration.

    Notes
    -----
    - Only coroutine functions are supported; synchronous callables raise an assertion.
    - A write is a scoped task, awaited by its scope before the scope ends.
    - Where spawning is refused - while the disposables of a scope are prepared or disposed, and
      outside of any scope - the write is awaited in place, and its latency adds to the call.
    """

    def _wrap(
        function: Callable[Args, Coroutine[None, None, Result]],
    ) -> CachedExternally[Args, Result, Key]:
        assert is_asynchronous(function), "Cache requires an async function"  # nosec: B101
        cached = _ExternalCache(
            function,
            make_key=make_key,
            read=read,
            write=write,
            clear=clear,
        )
        markcoroutinefunction(cached)  # recognizable as a coroutine function, as `cache` is
        return cached

    return _wrap


class _ExternalCache[**Args, Result, Key: Hashable]:
    def __init__(
        self,
        function: Callable[Args, Coroutine[None, None, Result]],
        /,
        make_key: CacheMakeKey[Args, Key],
        read: CacheRead[Key, Result],
        write: CacheWrite[Key, Result],
        clear: CacheClear[Key] | None,
    ) -> None:
        # before anything is set here - it copies the attributes of the function, which may be
        # another cache, whose state would replace the one of this
        update_wrapper(self, function)
        # the only method an attribute of the function could hide - others are read from the class
        self.__dict__.pop("clear_cache", None)
        self._function: Callable[Args, Coroutine[None, None, Result]] = function
        self._make_key: CacheMakeKey[Args, Key] = make_key
        self._read: CacheRead[Key, Result] = read
        self._write: CacheWrite[Key, Result] = write
        self._clear: CacheClear[Key] | None = clear

    async def _writing(
        self,
        key: Key,
        value: Result,
    ) -> None:
        # best effort - a failed write must not fail the scope which spawned it
        try:
            await self._write(key=key, value=value)

        except Exception as exc:
            ctx.log_error(
                "Failed to write the cache entry",
                exception=exc,
            )

    async def clear_cache(
        self,
        key: Key | None = None,
    ) -> None:
        if self._clear is None:
            return

        await self._clear(key)

    async def __call__(
        self,
        *args: Args.args,
        **kwargs: Args.kwargs,
    ) -> Result:
        key: Key = self._make_key(
            *args,
            **kwargs,
        )

        entry: Result | None = await self._read(key)
        if entry is None:
            result: Result = await self._function(*args, **kwargs)
            if ScopeTaskGroup.spawning():
                ctx.spawn(  # write the value asynchronously
                    self._writing,
                    key=key,
                    value=result,
                )

            else:  # scoped tasks are refused here, write in place instead
                await self._writing(
                    key=key,
                    value=result,
                )

            return result

        return entry
