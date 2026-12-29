import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from functools import wraps
from typing import Annotated

import pytest

from haiway.attributes.function import Function
from haiway.attributes.validation import ValidationError, Validator, Verifier
from haiway.types import Alias, Default, DefaultEnv


def test_validate_arguments_skip_consumed_kwargs_in_variadic() -> None:
    def foo(user: int, *, tag: str, **extras: str) -> dict[str, object]:
        return {"user": user, "tag": tag, "extras": extras}

    parametrized = Function(foo)

    result = parametrized(user=1, tag="alpha", note="beta")

    assert result == {"user": 1, "tag": "alpha", "extras": {"note": "beta"}}


def test_validate_arguments_with_positional_only_and_keyword() -> None:
    def foo(user_id: int, /, label: str, *, weight: float = 1.0) -> tuple[int, str, float]:
        return (user_id, label, weight)

    parametrized = Function(foo)

    assert parametrized(4, "item") == (4, "item", 1.0)
    assert parametrized(5, label="text", weight=2.5) == (5, "text", 2.5)

    with pytest.raises(TypeError):
        parametrized(user_id=3, label="x")  # ty: ignore[positional-only-parameter-as-kwarg]


def test_validate_arguments_with_variadic_positional() -> None:
    def foo(*values: int) -> tuple[int, ...]:
        return values

    parametrized = Function(foo)

    assert parametrized(1, 2, 3) == (1, 2, 3)


def test_validate_arguments_raises_on_duplicate_positional_keyword() -> None:
    def foo(value: int, extra: int = 0) -> int:
        return value + extra

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        parametrized(1, value=2)  # ty: ignore[parameter-already-assigned]


def test_validate_arguments_rejects_unexpected_keyword_without_variadic() -> None:
    def foo(value: int) -> int:
        return value

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        parametrized(value=1, other=2)  # ty: ignore[unknown-argument]


def test_validate_arguments_missing_required_positional_raises_type_error() -> None:
    def foo(value: int) -> int:
        return value

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        parametrized()  # ty: ignore[missing-argument]


def test_validate_arguments_missing_required_keyword_only_raises_type_error() -> None:
    def foo(*, flag: bool) -> bool:
        return flag

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        parametrized()  # ty: ignore[missing-argument]


def test_validate_arguments_variadic_positional_type_error_is_wrapped() -> None:
    def foo(*values: int) -> tuple[int, ...]:
        return values

    parametrized = Function(foo)

    with pytest.raises(ValidationError) as excinfo:
        parametrized(1, "oops", 3)  # ty: ignore[invalid-argument-type]

    assert excinfo.value.path[-1] == ".values"


def test_validate_arguments_keyword_form_for_positional_or_keyword() -> None:
    def foo(value: int, other: int = 2) -> tuple[int, int]:
        return (value, other)

    parametrized = Function(foo)

    assert parametrized(value=5) == (5, 2)
    assert parametrized(value=5, other=7) == (5, 7)


def test_validate_arguments_preserves_keyword_only_call() -> None:
    def foo(*, flag: bool) -> bool:
        return flag

    parametrized = Function(foo)

    assert parametrized(flag=True) is True


def test_validate_arguments_extra_positional_without_variadic_raises_type_error() -> None:
    def foo(first: int, second: int) -> int:
        return first + second

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        parametrized(1, 2, 3)  # ty: ignore[too-many-positional-arguments]


def test_validate_arguments_supports_aliases_for_keywords() -> None:
    def foo(
        user_id: Annotated[int, Alias("user")],
        *,
        tag: Annotated[str, Alias("label")],
    ) -> tuple[int, str]:
        return (user_id, tag)

    parametrized = Function(foo)

    assert parametrized(user=7, label="green") == (7, "green")  # ty: ignore[missing-argument, unknown-argument]
    assert parametrized(user_id=8, tag="blue") == (8, "blue")


def test_validate_arguments_accepts_alias_and_canonical_for_different_params() -> None:
    def foo(
        user_id: Annotated[int, Alias("user")],
        *,
        tag: Annotated[str, Alias("label")],
    ) -> tuple[int, str]:
        return (user_id, tag)

    parametrized = Function(foo)

    assert parametrized(user=7, tag="blue") == (7, "blue")  # ty: ignore[missing-argument, unknown-argument]


def test_validate_arguments_fails_with_conflicting_alias_and_keyword() -> None:
    def foo(
        user_id: Annotated[int, Alias("user")],
    ) -> int:
        return user_id

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        assert parametrized(user_id=1, user=2) == 2  # ty: ignore[unknown-argument]

    with pytest.raises(TypeError):
        assert parametrized(user=2, user_id=1) == 1  # ty: ignore[unknown-argument]


def test_validate_arguments_fails_with_alias_and_canonical_for_same_param() -> None:
    def foo(
        user_id: Annotated[int, Alias("user")],
        *,
        tag: Annotated[str, Alias("label")],
    ) -> tuple[int, str]:
        return (user_id, tag)

    parametrized = Function(foo)

    with pytest.raises(TypeError):
        assert parametrized(user=7, user_id=8, tag="blue") == (8, "blue")  # ty: ignore[unknown-argument]

    with pytest.raises(TypeError):
        assert parametrized(7, tag="blue", label="green") == (7, "green")  # ty: ignore[unknown-argument]


def test_resolves_literal_default_marker() -> None:
    def foo(name: str, greeting: str = Default("hello")) -> str:
        return f"{greeting}, {name}"

    parametrized = Function(foo)

    assert parametrized("bob") == "hello, bob"
    assert parametrized("bob", greeting="hi") == "hi, bob"
    assert parametrized("bob", "hi") == "hi, bob"


def test_resolves_factory_default_marker() -> None:
    produced: list[int] = []

    def next_value() -> int:
        produced.append(len(produced))
        return len(produced)

    def foo(value: int = Default(factory=next_value)) -> int:
        return value

    parametrized = Function(foo)

    # the factory is resolved per call, not once at wrapping
    assert parametrized() == 1
    assert parametrized() == 2
    assert parametrized(10) == 10


def test_resolves_env_default_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HAIWAY_TEST_FUNCTION_DEFAULT", "from-env")

    def foo(token: str = DefaultEnv("HAIWAY_TEST_FUNCTION_DEFAULT", required=True)) -> str:
        return token

    parametrized = Function(foo)

    assert parametrized() == "from-env"


def test_resolves_keyword_only_default_marker() -> None:
    def foo(name: str, *, suffix: str = Default("!")) -> str:
        return f"{name}{suffix}"

    parametrized = Function(foo)

    assert parametrized("bob") == "bob!"
    assert parametrized("bob", suffix="?") == "bob?"


def test_resolves_positional_only_default_marker() -> None:
    def foo(value: int = Default(7), /) -> int:
        return value

    parametrized = Function(foo)

    assert parametrized() == 7
    assert parametrized(1) == 1


def test_resolves_aliased_default_marker() -> None:
    def foo(value: Annotated[int, Alias("val")] = Default(3)) -> int:
        return value

    parametrized = Function(foo)

    assert parametrized() == 3
    assert parametrized(val=5) == 5  # ty: ignore[unknown-argument]


def test_validates_resolved_default_marker() -> None:
    def foo(value: int = Default("not an int")) -> int:  # ty: ignore[invalid-parameter-default]
        return value

    parametrized = Function(foo)

    with pytest.raises(ValidationError):
        parametrized()


def test_keeps_plain_defaults_untouched() -> None:
    marker: list[int] = []

    def foo(value: list[int] = marker) -> list[int]:
        return value

    parametrized = Function(foo)

    # a plain default is bound by python and is not validated or coerced
    assert parametrized() is marker


def test_positional_only_name_passes_to_variadic_keywords() -> None:
    def foo(a: int, /, **kw: int) -> tuple[int, dict[str, int]]:
        return (a, kw)

    assert Function(foo)(1, a=2) == (1, {"a": 2})


def test_positional_or_keyword_alias_still_duplicates() -> None:
    def foo(a: Annotated[int, Alias("x")], **kw: int) -> int:
        return a

    with pytest.raises(TypeError):
        Function(foo)(1, x=2)


def test_alias_on_positional_only_is_refused() -> None:
    def foo(a: Annotated[int, Alias("x")], /) -> int:
        return a

    with pytest.raises(TypeError):
        Function(foo)


def test_alias_on_variadic_positional_is_refused() -> None:
    def foo(*a: Annotated[int, Alias("x")]) -> int:
        return 0

    with pytest.raises(TypeError):
        Function(foo)


def test_alias_on_variadic_keyword_is_refused() -> None:
    def foo(**a: Annotated[int, Alias("x")]) -> int:
        return 0

    with pytest.raises(TypeError):
        Function(foo)


def test_return_validator_transforms_sync_result() -> None:
    def foo() -> Annotated[int, Validator(lambda value: value + 1)]:
        return 1

    assert Function(foo)() == 2


def test_return_verifier_rejects_sync_result() -> None:
    def check(value: int) -> int:
        if value < 0:
            raise ValueError("negative")

        return value

    def foo(value: int) -> Annotated[int, Verifier(check)]:
        return value

    parametrized = Function(foo)

    assert parametrized(1) == 1
    with pytest.raises(ValidationError):
        parametrized(-1)


def test_return_type_is_validated() -> None:
    def foo() -> Annotated[int, Validator(lambda value: value)]:
        return "text"  # ty: ignore[invalid-explicit-return]

    with pytest.raises(ValidationError):
        Function(foo)()


@pytest.mark.asyncio
async def test_return_validated_for_async_function() -> None:
    def check(value: int) -> int:
        if value < 0:
            raise ValueError("negative")

        return value

    async def foo(
        value: int,
    ) -> Annotated[int, Validator(lambda value: value + 1), Verifier(check)]:
        return value

    parametrized = Function(foo)

    assert await parametrized(1) == 2
    with pytest.raises(ValidationError):
        await parametrized(-5)


def test_plain_return_is_not_checked() -> None:
    def foo() -> int:
        return "text"  # ty: ignore[invalid-explicit-return]

    parametrized = Function(foo)

    assert parametrized() == "text"
    assert parametrized.attribute_annotations("return") == ()


def test_annotated_return_of_generator_is_refused() -> None:
    def foo() -> Annotated[Generator[int], Validator(lambda value: value)]:
        yield 1

    with pytest.raises(TypeError):
        Function(foo)


def test_annotated_return_of_async_generator_is_refused() -> None:
    async def foo() -> Annotated[AsyncGenerator[int], Validator(lambda value: value)]:
        yield 1

    with pytest.raises(TypeError):
        Function(foo)


def test_annotations_cover_every_parameter_with_variadics() -> None:
    def foo(
        a: Annotated[int, (1,)],
        /,
        b: Annotated[str, Alias("bee"), (2,)],
        *rest: Annotated[float, (3,)],
        c: Annotated[int, (4,)] = 1,
        **kw: Annotated[str, (5,)],
    ) -> Annotated[int, (6,), Verifier(lambda value: value)]:
        return 1

    parametrized = Function(foo)

    names = ("a", "b", "rest", "c", "kw", "return")
    assert [parametrized.attribute_annotations(name) for name in names] == [
        ((1,),),
        ((2,),),
        ((3,),),
        ((4,),),
        ((5,),),
        ((6,),),
    ]


def test_annotations_of_unknown_parameter_raise_key_error() -> None:
    def foo(value: int) -> int:
        return value

    with pytest.raises(KeyError, match="other"):
        Function(foo).attribute_annotations("other")


def test_annotations_of_plain_return_are_empty() -> None:
    def foo(value: int) -> int:
        return value

    assert Function(foo).attribute_annotations("return") == ()


def _positive(value: int) -> int:
    if value <= 0:
        raise ValueError("not positive")

    return value


def _wrapped[**Arguments, Result](
    function: Callable[Arguments, Result],
) -> Callable[Arguments, Result]:
    @wraps(function)
    def wrapper(*args: Arguments.args, **kwargs: Arguments.kwargs) -> Result:
        return function(*args, **kwargs)

    return wrapper


def test_annotated_return_of_wrapped_coroutine_function_is_awaited_then_validated() -> None:
    calls: list[int] = []

    @_wrapped
    async def foo(value: int) -> Annotated[int, Verifier(_positive)]:
        calls.append(value)
        return value

    parametrized = Function(foo)

    assert asyncio.run(parametrized(2)) == 2
    with pytest.raises(ValidationError):
        asyncio.run(parametrized(-1))

    assert calls == [2, -1]


def test_annotated_return_of_wrapped_generator_function_is_refused() -> None:
    @_wrapped
    def foo() -> Annotated[Generator[int], Validator(lambda value: value)]:
        yield 1

    with pytest.raises(TypeError):
        Function(foo)


def test_annotated_return_of_wrapped_async_generator_function_is_refused() -> None:
    @_wrapped
    async def foo() -> Annotated[AsyncGenerator[int], Validator(lambda value: value)]:
        yield 1

    with pytest.raises(TypeError):
        Function(foo)


type _Positive = Annotated[int, Verifier(_positive)]
type _PositiveAgain = _Positive


@pytest.mark.parametrize("alias", [_Positive, _PositiveAgain])
def test_return_typed_as_alias_of_annotated_is_validated(alias: object) -> None:
    def foo(value: int) -> alias:  # ty: ignore[invalid-type-form]
        return value

    parametrized = Function(foo)

    assert parametrized(1) == 1
    with pytest.raises(ValidationError):
        parametrized(-1)


def test_return_typed_as_alias_of_plain_type_is_not_validated() -> None:
    type Plain = int

    def foo(value: int) -> Plain:
        return value

    parametrized = Function(foo)

    assert parametrized(-1) == -1


def test_arguments_and_result_carry_extras() -> None:
    marker = object()

    def foo(
        value: Annotated[int, marker],
        /,
        *rest: Annotated[int, "text"],
    ) -> Annotated[int, marker, Verifier(_positive)]:
        return value

    parametrized = Function(foo)

    assert parametrized.attribute_annotations("value") == (marker,)
    assert parametrized.attribute_annotations("value", object) == (marker,)
    assert parametrized.attribute_annotations("value", int) == ()
    assert parametrized.attribute_annotations("rest") == ()
    assert parametrized.attribute_annotations("return") == (marker,)


def test_annotated_return_of_sync_wrapper_of_coroutine_function_is_validated_directly() -> None:
    @_wrapped
    async def foo(value: int) -> Annotated[int, Verifier(_positive)]:
        return value

    @wraps(foo)
    def blocking(value: int) -> int:
        return asyncio.run(foo(value))

    parametrized = Function(blocking)

    assert parametrized(2) == 2
    with pytest.raises(ValidationError):
        parametrized(-1)


def test_canonical_keyword_wins_over_alias_regardless_of_keyword_order() -> None:
    def foo(a: Annotated[int, Alias("b")], b: int) -> tuple[int, int]:
        return (a, b)

    parametrized = Function(foo)

    assert parametrized(a=1, b=2) == (1, 2)
    assert parametrized(b=2, a=1) == (1, 2)
    assert parametrized(1, b=2) == (1, 2)
