from collections.abc import Callable

__all__ = (
    "retry_catching_predicate",
    "retry_delay_function",
)


def retry_catching_predicate(
    catching: Callable[[Exception], bool] | type[Exception],
    /,
) -> Callable[[Exception], bool]:
    if isinstance(catching, type):

        def check(exc: Exception) -> bool:
            return isinstance(exc, catching)

        return check

    return catching


def retry_delay_function(
    delay: Callable[[int, Exception], float] | float | int | None,
    /,
) -> Callable[[int, Exception], float] | None:
    # none when the retry is immediate
    match delay:
        case None:
            return None

        case float(strict) | int(strict):
            seconds: float = float(strict)

            def fixed(attempt: int, exc: Exception) -> float:
                return seconds

            return fixed

        case make_delay:
            return make_delay
