from collections.abc import Callable
from math import isfinite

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
) -> Callable[[int, Exception], float]:
    match delay:
        case None:
            seconds: float = 0.0

        case bool():
            raise ValueError(f"Retry delay has to be a number of seconds, not {delay!r}")

        case float(strict) | int(strict):
            if not isfinite(strict) or strict < 0:
                raise ValueError(f"Retry delay has to be finite and not negative, got {strict!r}")

            seconds = float(strict)

        case make_delay:
            return make_delay

    def fixed(
        attempt: int,
        exc: Exception,
    ) -> float:
        return seconds

    return fixed
