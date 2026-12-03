import math
from collections.abc import Mapping, Sequence
from copy import copy, deepcopy
from typing import Any

from pytest import mark, raises

from haiway import Function, Jobs, State, ValidationError
from haiway.context.jobs import InMemoryJobStore, RegisteredJob
from haiway.context.jobs.binding import current_session


class A(State):
    n: int


class B(State):
    m: int


class R(State):
    x: float


class Box[Value](State):
    value: Value


class Names(State):
    values: Mapping[str, str]
    items: Sequence[str] = ()


@Jobs.register(name="r")
async def named(argument: A) -> R:
    return R(x=argument.n)


@Jobs.register
async def process(argument: A) -> R:
    return R(x=argument.n)


@Jobs.register
async def nothing(argument: A) -> None:
    return None


@Jobs.register
async def boxed(argument: Box[int]) -> Box[str]:
    return Box(value=str(argument.value))


@Jobs.register
async def names(argument: Names) -> None:
    return None


def test_name_is_given() -> None:
    assert named.name == "r"


def test_name_defaults_to_function_name() -> None:
    assert process.name == "process"


def test_name_is_the_bare_name_of_a_nested_function() -> None:
    def outer() -> RegisteredJob[A, R]:
        @Jobs.register()
        async def inner(argument: A) -> R:
            return R(x=1)

        return inner

    assert outer().name == "inner"


def test_bare_decorator_registers_with_defaults() -> None:
    @Jobs.register
    async def bare(argument: A) -> R:
        return R(x=argument.n)

    registered: RegisteredJob[A, R] = bare
    assert registered.name == "bare"
    assert registered.retry_limit == 0
    assert registered.result is R
    assert bare.encode(A(n=1)) == '{"n":1}'


def test_bare_decorator_checks_the_signature() -> None:
    async def untyped(argument: int) -> R:
        return R(x=argument)

    decorating: Any = Jobs.register

    with raises(TypeError):
        decorating(untyped)


def test_given_name_wins_over_function_name() -> None:
    @Jobs.register(name="r_other")
    async def other(argument: A) -> R:
        return R(x=1)

    assert other.name == "r_other"


def test_empty_given_name_raises() -> None:
    with raises(ValueError):
        Jobs.register(name="")


def test_function_without_name_raises_type_error() -> None:
    class Callable:
        async def __call__(self, argument: A) -> R:
            return R(x=1)

    with raises(TypeError):
        Jobs.register()(Callable())


def test_function_with_empty_name_raises_value_error() -> None:
    async def function(argument: A) -> R:
        return R(x=1)

    function.__name__ = ""

    with raises(ValueError):
        Jobs.register()(function)


def test_function_with_non_string_name_raises_type_error() -> None:
    class Callable:
        __name__: Any = 5

        async def __call__(self, argument: A) -> R:
            return R(x=1)

    with raises(TypeError):
        Jobs.register()(Callable())


def test_a_callable_object_is_rejected_as_a_function_is_required() -> None:
    class Callable:
        async def __call__(self, argument: A) -> R:
            return R(x=1)

    decorating: Any = Jobs.register(name="r")

    with raises(TypeError):
        decorating(Callable())


def test_docstring_explains_the_default_name() -> None:
    assert Jobs.register.__doc__ is not None
    assert "__name__" in Jobs.register.__doc__
    assert "rename" in Jobs.register.__doc__.lower()


_DEFAULT = A(n=1)


async def _int_argument(a: int) -> R: ...
async def _two_arguments(a: A, b: B) -> R: ...
async def _no_argument() -> R: ...
async def _default_argument(a: A = _DEFAULT) -> R: ...
async def _keyword_only(*, a: A) -> R: ...
async def _variadic(*a: A) -> R: ...
async def _optional_argument(a: A | None) -> R: ...
async def _int_result(a: A) -> int: ...
async def _optional_result(a: A) -> R | None: ...


def _with_annotations(annotations: dict[str, Any]) -> Any:
    async def function(a: Any) -> None: ...

    function.__annotations__ = annotations
    return function


_unannotated = _with_annotations({"return": R})
_unannotated_result = _with_annotations({"a": A})
_state_instance_result = _with_annotations({"a": A, "return": "Missing"})
_unknown_argument = _with_annotations({"a": "Missing", "return": R})


@mark.parametrize(
    "function",
    (
        _int_argument,
        _two_arguments,
        _no_argument,
        _default_argument,
        _keyword_only,
        _variadic,
        _unannotated,
        _optional_argument,
        _int_result,
        _unannotated_result,
        _optional_result,
        _state_instance_result,
        _unknown_argument,
    ),
)
def test_unsuitable_function_raises_type_error(function: Any) -> None:
    with raises(TypeError):
        Jobs.register(name="r")(function)


def test_non_callable_raises_type_error() -> None:
    bad: Any = 5

    with raises(TypeError):
        Jobs.register(name="r")(bad)


def test_result_class_is_the_annotation() -> None:
    assert process.result is R
    assert nothing.result is type(None)
    assert boxed.result is Box[str]


def test_quoted_annotations_are_resolved() -> None:
    async def function(argument: Any) -> Any:
        return R(x=1)

    function.__annotations__ = {"argument": "A", "return": "R"}
    registered = Jobs.register(name="q")(function)

    assert registered.result is R
    assert registered.encode(A(n=1)) == '{"n":1}'


def test_retry_defaults_to_none() -> None:
    @Jobs.register
    async def plain(argument: A) -> None:
        return None

    assert plain.retry_limit == 0
    assert plain.retry_delay(1, ValueError()) == 0.0
    assert plain.retry_catching(ValueError()) is True


def test_retry_settings_are_kept() -> None:
    @Jobs.register(retry_limit=2, retry_delay=0.5, retry_catching=ConnectionError)
    async def retried(argument: A) -> None:
        return None

    assert retried.retry_limit == 2
    assert retried.retry_delay(1, ValueError()) == 0.5
    assert retried.retry_catching(ConnectionError()) is True
    assert retried.retry_catching(ValueError()) is False


def test_retry_delay_and_catching_accept_callables() -> None:
    @Jobs.register(
        retry_limit=3,
        retry_delay=lambda retry, error: retry * 2.0,
        retry_catching=lambda error: "again" in str(error),
    )
    async def retried(argument: A) -> None:
        return None

    assert retried.retry_delay(3, ValueError()) == 6.0
    assert retried.retry_catching(ValueError("again")) is True
    assert retried.retry_catching(ValueError("no")) is False


@mark.parametrize(
    "settings",
    [
        {"retry_limit": -1},
        {"retry_delay": -0.1},
        {"retry_delay": float("nan")},
        {"retry_delay": float("inf")},
        {"retry_delay": -1},
        {"retry_delay": 1e300},
    ],
)
def test_retry_settings_out_of_range_are_refused(settings: dict[str, Any]) -> None:
    with raises(ValueError, match="retry_"):
        Jobs.register(**settings)


def test_encode_gives_the_stored_argument() -> None:
    assert process.encode(A(n=3)) == '{"n":3}'
    assert process.result is R
    assert nothing.result is type(None)


@mark.asyncio
async def test_direct_call_runs_the_function() -> None:
    assert await process(A(n=3)) == R(x=3)


@mark.parametrize("argument", (B(m=1), None, '{"n":1}', 1))
def test_direct_call_with_wrong_argument_raises_validation_error(argument: Any) -> None:
    with raises(ValidationError):
        process(argument)


def test_call_of_a_specialized_generic_argument() -> None:
    assert boxed.encode(Box[int](value=1)) == '{"value":1}'
    wrong: Any = Box[str](value="a")

    with raises(ValidationError):
        boxed.encode(wrong)


@mark.parametrize("argument", (B(m=1), None, '{"n":1}', 1))
def test_encode_with_wrong_argument_raises_validation_error(argument: Any) -> None:
    with raises(ValidationError):
        process.encode(argument)


def test_call_with_nan_raises_value_error() -> None:
    class Floating(State):
        x: float

    @Jobs.register
    async def floating(argument: Floating) -> None:
        return None

    with raises(ValueError):
        floating.encode(Floating(x=math.nan))


@mark.parametrize(
    "argument",
    (
        Names(values={"k": "a\x00b"}),
        Names(values={"a\x00b": "v"}),
        Names(values={}, items=("fine", "a\x00")),
        Names(values={"\x00": ""}),
        Names(values={"k": "a\ud800b"}),
        Names(values={"a\udfff": "v"}),
        Names(values={}, items=("fine", "\ud83d")),
    ),
)
def test_call_with_nul_or_unpaired_surrogate_raises_value_error(argument: Names) -> None:
    with raises(ValueError):
        names.encode(argument)


def test_call_with_a_paired_surrogate_is_accepted() -> None:
    assert names.encode(Names(values={"k": "\U0001f600"})) is not None


def test_call_with_escaped_nul_text_is_accepted() -> None:
    argument = Names(values={"k": "\\u0000"})

    assert names.encode(argument) == '{"values":{"k":"\\\\u0000"},"items":[]}'


def test_call_with_nested_non_ascii_text_is_accepted() -> None:
    assert names.encode(Names(values={"ключ": "значение"}, items=("😀",))) is not None


@mark.asyncio
async def test_bind_decodes_stored_argument_and_runs() -> None:
    call = process.bind('{"n":4}')

    assert await call() == R(x=4)


@mark.asyncio
async def test_bind_ignores_unknown_keys() -> None:
    call = process.bind('{"n":4,"added_later":true}')

    assert await call() == R(x=4)


@mark.asyncio
async def test_bind_can_be_run_for_each_attempt() -> None:
    call = process.bind('{"n":4}')

    assert await call() == await call()


@mark.parametrize("stored", ("{", "[]", '{"n":"x"}', "{}", '{"n":NaN}', ""))
def test_bind_raises_value_error_when_decoding_fails(stored: str) -> None:
    with raises(ValueError):
        process.bind(stored)


def test_bind_runs_nothing_before_it_is_called() -> None:
    calls: list[int] = []

    @Jobs.register
    async def recording(argument: A) -> None:
        calls.append(argument.n)

    recording.bind('{"n":1}')

    assert calls == []


def test_registered_job_is_immutable() -> None:
    job: Any = process

    with raises(AttributeError):
        job.name = "other"
    with raises(AttributeError):
        del job.name
    with raises(AttributeError):
        job._name = "other"
    with raises(AttributeError):
        job.extra = 1
    assert process.name == "process"


def test_registered_job_is_final() -> None:
    with raises(TypeError):
        type("Sub", (RegisteredJob,), {})


@mark.parametrize(
    "settings",
    [{"retry_limit": True}, {"retry_limit": 1.0}, {"retry_delay": True}],
)
def test_bool_retry_settings_are_refused(settings: dict[str, Any]) -> None:
    with raises(ValueError, match="retry_"):
        Jobs.register(**settings)


def test_a_copy_of_a_registered_job_is_the_job_itself() -> None:
    assert copy(process) is process
    assert deepcopy(process) is process


def test_registered_job_is_a_function() -> None:
    assert isinstance(process, Function)
    assert process.__name__ == "process"


def test_registered_job_is_constructed_from_the_function() -> None:
    async def direct(argument: A) -> R:
        return R(x=argument.n)

    job = RegisteredJob(direct, name="direct", retry_limit=2)

    assert job.name == "direct"
    assert job.retry_limit == 2
    assert job.result is R


def test_time_limit_defaults_to_an_hour() -> None:
    assert process.time_limit == 3600.0


def test_time_limit_is_kept() -> None:
    @Jobs.register(time_limit=2)
    async def limited(argument: A) -> None:
        return None

    assert limited.time_limit == 2.0


@mark.parametrize("time_limit", (0, -1, -0.5, math.nan, math.inf, -math.inf, True))
def test_time_limit_out_of_range_is_refused(time_limit: Any) -> None:
    with raises(ValueError, match="time_limit"):
        Jobs.register(time_limit=time_limit)


def test_the_name_is_refused_before_the_decorator_is_applied() -> None:
    with raises(ValueError, match="name"):
        Jobs.register(name="", time_limit=1)


def test_registered_job_freezes_after_construction() -> None:
    with raises(AttributeError):
        process._call = lambda argument: None  # pyright: ignore[reportAttributeAccessIssue]


@mark.parametrize("settings", [{"retry_delay": 3.15e8}, {"retry_delay": 0}, {"retry_delay": 1.5}])
def test_retry_delay_within_ten_years_is_accepted(settings: dict[str, Any]) -> None:
    Jobs.register(**settings)


def test_encode_result_gives_json_and_null() -> None:
    assert process.encode_result(R(x=1.5)) == '{"x":1.5}'
    assert nothing.encode_result(None) == "null"


def test_encode_result_of_another_class_raises() -> None:
    wrong: Any = A(n=1)

    with raises(TypeError):
        process.encode_result(wrong)

    with raises(TypeError):
        process.encode_result(None)


def test_decode_result_is_lenient() -> None:
    assert process.decode_result('{"x":2,"added_later":1}') == R(x=2)
    assert nothing.decode_result("null") is None


@mark.parametrize("text", ("{", "[]", '{"x":"a"}', ""))
def test_decode_result_raises_value_error_when_decoding_fails(text: str) -> None:
    with raises(ValueError):
        process.decode_result(text)


def test_decode_result_of_none_requires_null() -> None:
    with raises(ValueError):
        nothing.decode_result("{}")


def test_a_name_is_registered_once() -> None:
    @Jobs.register(name="registered_once")
    async def first(argument: A) -> R:
        return R(x=1)

    with raises(ValueError, match="registered_once"):

        @Jobs.register(name="registered_once")
        async def second(argument: A) -> R:
            return R(x=2)

    assert first.name == "registered_once"


def test_a_function_name_is_registered_once() -> None:
    with raises(ValueError, match="process"):
        Jobs.register(process._call)  # pyright: ignore[reportPrivateUsage]


def test_a_refused_registration_leaves_the_name_free() -> None:
    async def untyped(argument: int) -> R:
        return R(x=argument)

    decorating: Any = Jobs.register(name="refused_once")
    with raises(TypeError):
        decorating(untyped)

    @Jobs.register(name="refused_once")
    async def typed(argument: A) -> R:
        return R(x=1)

    assert typed.name == "refused_once"


@mark.asyncio
async def test_a_job_is_not_registered_while_a_scope_is_open() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        with raises(RuntimeError):

            @Jobs.register(name="registered_late")
            async def late(argument: A) -> R:
                return R(x=1)

    @Jobs.register(name="registered_late")
    async def late_again(argument: A) -> R:
        return R(x=1)

    assert late_again.name == "registered_late"


@mark.asyncio
async def test_registering_is_allowed_again_once_every_scope_closed() -> None:
    first = Jobs.scope(store=InMemoryJobStore())
    second = Jobs.scope(store=InMemoryJobStore())
    async with first:
        async with second:
            pass

        with raises(RuntimeError):
            Jobs.register(name="registered_between")(_unregistered)

    @Jobs.register(name="registered_after")
    async def after(argument: A) -> R:
        return R(x=1)

    assert after.name == "registered_after"


@mark.asyncio
async def test_a_scope_which_failed_does_not_keep_registering_closed() -> None:
    with raises(ZeroDivisionError):
        async with Jobs.scope(store=InMemoryJobStore()):
            1 / 0  # noqa: B018

    @Jobs.register(name="registered_after_failure")
    async def after(argument: A) -> R:
        return R(x=1)

    assert after.name == "registered_after_failure"


async def _unregistered(argument: A) -> R:
    return R(x=1)


@mark.asyncio
async def test_a_runtime_only_knows_the_jobs_registered_when_it_was_entered() -> None:
    sessions: list[Any] = []
    async with Jobs.scope(store=InMemoryJobStore()):
        sessions.append(current_session())

    @Jobs.register(name="registered_after_the_first")
    async def later(argument: A) -> R:
        return R(x=1)

    async with Jobs.scope(store=InMemoryJobStore()):
        sessions.append(current_session())

    assert "registered_after_the_first" not in sessions[0]._jobs
    assert sessions[1]._jobs["registered_after_the_first"] is later
    assert process.name in sessions[0]._jobs


@mark.asyncio
async def test_the_jobs_a_runtime_took_cannot_be_changed() -> None:
    async with Jobs.scope(store=InMemoryJobStore()):
        jobs: Any = current_session()._jobs  # pyright: ignore[reportPrivateUsage]

        with raises(TypeError):
            jobs["added"] = process
