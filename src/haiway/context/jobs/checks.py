from math import isfinite
from typing import Final

__all__ = (
    "MAXIMUM_PAGE_LIMIT",
    "MINIMUM_PAGE_LIMIT",
    "check_page_limit",
    "check_retry_delay",
    "check_time_limit",
)

MINIMUM_PAGE_LIMIT: Final[int] = 1
MAXIMUM_PAGE_LIMIT: Final[int] = 1000


def check_time_limit(
    name: str,
    time_limit: float,
) -> None:
    if isinstance(time_limit, bool) or not isfinite(time_limit) or time_limit <= 0:
        raise ValueError(
            f"Job claim time limit of {name!r} has to be finite and above 0: {time_limit!r}"
        )


def check_retry_delay(delay: float) -> None:
    if isinstance(delay, bool) or not isfinite(delay) or delay < 0:
        raise ValueError(f"Job retry delay has to be finite and not below 0: {delay!r}")


def check_page_limit(limit: int) -> None:
    if isinstance(limit, bool) or not MINIMUM_PAGE_LIMIT <= limit <= MAXIMUM_PAGE_LIMIT:
        raise ValueError(
            f"Job query limit has to be between {MINIMUM_PAGE_LIMIT}"
            f" and {MAXIMUM_PAGE_LIMIT}: {limit!r}"
        )
