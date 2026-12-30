import sys
from collections.abc import Callable
from inspect import iscoroutinefunction, signature
from typing import Protocol

import pytest

from haiway import State, ctx, statemethod
from haiway.context import ContextMissing, ContextStateMissing


def _do_stuff(self: Example) -> str:
    """Do the stuff."""
    return self.stuff_doing()


class Example(State):
    stuff_doing: Callable[[], str]

    do_stuff = statemethod(_do_stuff)


@pytest.mark.asyncio
async def test_statemethod_class_call_resolves_from_ctx() -> None:
    async with ctx.scope("ex", Example(stuff_doing=lambda: "from-ctx")):
        assert Example.do_stuff() == "from-ctx"


@pytest.mark.asyncio
async def test_statemethod_instance_call_prefers_instance_over_ctx() -> None:
    # Instance with one behavior
    inst = Example(stuff_doing=lambda: "from-instance")

    # Different behavior present in context
    async with ctx.scope("ex", Example(stuff_doing=lambda: "from-ctx")):
        # Should use provided instance, not context
        assert inst.do_stuff() == "from-instance"


class DecoratedExample(State):
    stuff_doing: Callable[[], str]

    @statemethod
    def do_stuff(self) -> str:
        """Do the stuff."""
        return self.stuff_doing()


def test_statemethod_metadata_and_wrapped() -> None:
    assert DecoratedExample.do_stuff.__name__ == "do_stuff"  # ty: ignore[missing-attribute]
    assert DecoratedExample(stuff_doing=lambda: "ok").do_stuff.__name__ == "do_stuff"  # ty: ignore[missing-attribute]


@pytest.mark.skipif(sys.flags.optimize > 1, reason="docstrings stripped under -OO")
def test_statemethod_keeps_documentation() -> None:
    assert DecoratedExample.do_stuff.__doc__ == "Do the stuff."
    assert DecoratedExample(stuff_doing=lambda: "ok").do_stuff.__doc__ == "Do the stuff."


def test_statemethod_caches_bound_callables() -> None:
    assert Example.do_stuff is Example.do_stuff
    assert DecoratedExample.do_stuff is DecoratedExample.do_stuff


class Counting(State):
    step: int

    @statemethod
    async def advance(self, value: int) -> int:
        return value + self.step

    @statemethod
    def advance_now(self, value: int) -> int:
        return value + self.step


@pytest.mark.asyncio
async def test_statemethod_async_class_call_awaits_with_ctx_state() -> None:
    async with ctx.scope("count", Counting(step=2)):
        assert await Counting.advance(1) == 3


@pytest.mark.asyncio
async def test_statemethod_async_instance_call_uses_instance() -> None:
    async with ctx.scope("count", Counting(step=2)):
        assert await Counting(step=10).advance(1) == 11


def test_statemethod_keeps_coroutine_function_kind() -> None:
    assert iscoroutinefunction(Counting.advance)
    assert iscoroutinefunction(Counting(step=1).advance)
    assert not iscoroutinefunction(Counting.advance_now)
    assert not iscoroutinefunction(Counting(step=1).advance_now)


@pytest.mark.asyncio
async def test_statemethod_resolves_state_when_the_coroutine_is_created() -> None:
    async with ctx.scope("first", Counting(step=1)):
        pending = Counting.advance(0)

    async with ctx.scope("second", Counting(step=100)):
        assert await pending == 1


@pytest.mark.asyncio
async def test_statemethod_class_call_without_state_in_context_fails() -> None:
    async with ctx.scope("empty"):
        with pytest.raises(ContextStateMissing, match="Counting"):
            Counting.advance_now(1)


def test_statemethod_instance_access_binds_each_time() -> None:
    instance = Counting(step=1)
    assert instance.advance_now is not instance.advance_now
    assert instance.advance_now == instance.advance_now


class Parent(State):
    @statemethod
    def ping(self) -> str:
        return type(self).__name__


class Child(Parent):
    pass


@pytest.mark.asyncio
async def test_statemethod_inherited_class_call_resolves_the_subclass() -> None:
    async with ctx.scope("inherit", Child()):
        assert Child.ping() == "Child"
        assert Child.ping is Child.ping
        assert Child.ping is not Parent.ping


def _combine(
    self: Combining,
    first: int,
    second: int = 0,
    *rest: int,
    flag: bool = False,
    **extra: int,
) -> tuple[int, int, tuple[int, ...], bool, dict[str, int]]:
    """Combine the arguments."""
    return (self.base + first, second, rest, flag, extra)


class Combining(State):
    base: int

    combine = statemethod(_combine)

    @statemethod
    async def combine_later(self, first: int, *, scale: int = 1) -> int:
        return (self.base + first) * scale


@pytest.mark.asyncio
async def test_statemethod_passes_positional_keyword_and_star_arguments() -> None:
    async with ctx.scope("combine", Combining(base=100)):
        assert Combining.combine(1) == (101, 0, (), False, {})
        assert Combining.combine(1, 2) == (101, 2, (), False, {})
        assert Combining.combine(1, 2, 3, 4) == (101, 2, (3, 4), False, {})
        assert Combining.combine(first=1, second=2) == (101, 2, (), False, {})
        assert Combining.combine(1, flag=True, a=5, b=6) == (101, 0, (), True, {"a": 5, "b": 6})
        assert Combining.combine(*(1, 2, 3), flag=True, **{"c": 7}) == (
            101,
            2,
            (3,),
            True,
            {"c": 7},
        )

    instance = Combining(base=10)
    assert instance.combine(1, 2, 3, flag=True, a=5) == (11, 2, (3,), True, {"a": 5})


@pytest.mark.asyncio
async def test_statemethod_reports_bad_arguments_as_type_error() -> None:
    async with ctx.scope("combine", Combining(base=1)):
        with pytest.raises(TypeError):
            Combining.combine()  # ty: ignore[missing-argument]

        with pytest.raises(TypeError):
            Combining.combine(1, first=2)  # ty: ignore[parameter-already-assigned]

        with pytest.raises(TypeError):
            await Combining.combine_later(1, 2)  # ty: ignore[too-many-positional-arguments]

        with pytest.raises(TypeError):
            await Combining.combine_later(1, other=2)  # ty: ignore[unknown-argument]

        with pytest.raises(TypeError):
            Combining(base=1).combine()  # ty: ignore[missing-argument]


def test_statemethod_class_call_outside_of_a_scope_fails() -> None:
    with pytest.raises(ContextMissing):
        Combining.combine(1)

    with pytest.raises(ContextMissing):
        Counting.advance_now(1)  # a state which could be made is not made outside of a scope


@pytest.mark.asyncio
async def test_statemethod_class_call_of_a_missing_state_fails() -> None:
    async with ctx.scope("empty"):
        with pytest.raises(ContextStateMissing, match="Combining"):
            Combining.combine(1)

        with pytest.raises(ContextStateMissing, match="Combining"):
            await Combining.combine_later(1)


@pytest.mark.asyncio
async def test_statemethod_class_call_resolves_the_innermost_state() -> None:
    async with ctx.scope("outer", Combining(base=100)):
        async with ctx.scope("inner", Combining(base=200)):
            assert Combining.combine(1)[0] == 201

        assert Combining.combine(1)[0] == 101


def test_statemethod_keeps_coroutine_function_kind_with_arguments() -> None:
    assert iscoroutinefunction(Combining.combine_later)
    assert iscoroutinefunction(Combining(base=1).combine_later)
    assert not iscoroutinefunction(Combining.combine)
    assert not iscoroutinefunction(Combining(base=1).combine)


@pytest.mark.asyncio
async def test_statemethod_coroutine_created_in_an_outer_scope_keeps_its_state() -> None:
    async with ctx.scope("outer", Combining(base=100)):
        pending = Combining.combine_later(1, scale=2)
        async with ctx.scope("inner", Combining(base=200)):
            assert await pending == 202
            assert await Combining.combine_later(1, scale=2) == 402

        assert await Combining.combine_later(1) == 101


def test_statemethod_class_callable_describes_the_wrapped_function() -> None:
    assert Combining.combine.__name__ == "_combine"  # ty: ignore[missing-attribute]
    assert Combining.combine.__doc__ == "Combine the arguments."
    assert Combining.combine.__wrapped__ is _combine  # ty: ignore[missing-attribute]
    assert Combining.combine.__module__ == _combine.__module__
    assert Combining.combine.__qualname__ == "_combine"  # ty: ignore[missing-attribute]
    # follows the wrapped function, so it still shows the instance as its first parameter
    assert list(signature(Combining.combine).parameters) == [
        "self",
        "first",
        "second",
        "rest",
        "flag",
        "extra",
    ]
    assert Combining.combine_later.__name__ == "combine_later"  # ty: ignore[missing-attribute]
    assert list(signature(Combining.combine_later).parameters) == ["self", "first", "scale"]


def test_statemethod_instance_callable_is_bound_to_the_instance() -> None:
    instance = Combining(base=1)
    bound = instance.combine
    assert bound.__self__ is instance  # ty: ignore[missing-attribute]
    assert bound.__name__ == "_combine"  # ty: ignore[missing-attribute]
    assert list(signature(bound).parameters) == ["first", "second", "rest", "flag", "extra"]
    assert Combining.combine is Combining.combine
    assert Combining.combine_later is Combining.combine_later


class Base(State):
    @statemethod
    def kind(self) -> str:
        return type(self).__name__

    @statemethod
    async def kind_later(self) -> str:
        return type(self).__name__


class FirstKind(Base):
    pass


class SecondKind(Base):
    pass


@pytest.mark.asyncio
async def test_statemethod_of_a_base_resolves_the_state_of_each_subclass() -> None:
    async with ctx.scope("kinds", FirstKind(), SecondKind()):
        assert FirstKind.kind() == "FirstKind"
        assert SecondKind.kind() == "SecondKind"
        assert await FirstKind.kind_later() == "FirstKind"
        assert await SecondKind.kind_later() == "SecondKind"
        assert FirstKind.kind is FirstKind.kind
        assert SecondKind.kind is SecondKind.kind
        assert FirstKind.kind is not SecondKind.kind
        assert FirstKind.kind is not Base.kind


@pytest.mark.asyncio
async def test_statemethod_of_a_base_does_not_resolve_a_state_of_another_type() -> None:
    async with ctx.scope("kinds", FirstKind()):
        assert Base.kind() == "Base"  # the base is a state of its own, made from defaults
        assert FirstKind.kind() == "FirstKind"

    async with ctx.scope("kinds", Base()):
        assert FirstKind.kind() == "FirstKind"  # made from defaults, not taken from the base
        assert SecondKind.kind() == "SecondKind"


class _Tagging(Protocol):
    async def __call__[Value](self, value: Value, /) -> tuple[str, Value]: ...


class Tagging(State):
    tag: str = "default"

    @statemethod[_Tagging]
    async def tagged[Value](self, value: Value, /) -> tuple[str, Value]:
        return (self.tag, value)


@pytest.mark.asyncio
async def test_statemethod_with_a_protocol_behaves_as_without_it() -> None:
    assert iscoroutinefunction(Tagging.tagged)
    assert iscoroutinefunction(Tagging().tagged)
    assert Tagging.tagged is Tagging.tagged
    async with ctx.scope("tagging", Tagging(tag="ctx")):
        assert await Tagging.tagged(1) == ("ctx", 1)
        assert await Tagging(tag="instance").tagged(1) == ("instance", 1)
