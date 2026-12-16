from math import isfinite
from typing import Final

__all__ = (
    "MAXIMUM_PAGE_LIMIT",
    "MAXIMUM_TIME_LIMIT",
    "MINIMUM_PAGE_LIMIT",
    "MINIMUM_SCHEDULE_PERIOD",
    "check_page_limit",
    "check_retry_delay",
    "check_schedule_delay",
    "check_schedule_key",
    "check_schedule_period",
    "check_time_limit",
)

MINIMUM_PAGE_LIMIT: Final[int] = 1
MAXIMUM_PAGE_LIMIT: Final[int] = 1000
# seconds, 365 days: the maximum of a time limit and of a retry delay
MAXIMUM_TIME_LIMIT: Final[float] = 31_536_000.0
# seconds: the minimum period of a schedule
MINIMUM_SCHEDULE_PERIOD: Final[float] = 1.0


def check_time_limit(
    name: str,
    time_limit: float,
) -> None:
    if (
        isinstance(time_limit, bool)
        or not isfinite(time_limit)
        or time_limit <= 0
        or time_limit > MAXIMUM_TIME_LIMIT
    ):
        raise ValueError(
            f"Job claim time limit of {name!r} has to be finite, above 0 and at most"
            f" {MAXIMUM_TIME_LIMIT}: {time_limit!r}"
        )


def check_retry_delay(delay: float) -> None:
    if isinstance(delay, bool) or not isfinite(delay) or delay < 0 or delay > MAXIMUM_TIME_LIMIT:
        raise ValueError(
            f"Job retry delay has to be finite, not below 0 and at most"
            f" {MAXIMUM_TIME_LIMIT}: {delay!r}"
        )


def check_schedule_key(key: str) -> None:
    if not key:
        raise ValueError("Job schedule key must not be empty")


def check_schedule_period(period: float) -> None:
    if (
        isinstance(period, bool)
        or not isfinite(period)
        or period < MINIMUM_SCHEDULE_PERIOD
        or period > MAXIMUM_TIME_LIMIT
    ):
        raise ValueError(
            f"Job schedule period has to be finite, at least {MINIMUM_SCHEDULE_PERIOD} and at"
            f" most {MAXIMUM_TIME_LIMIT}: {period!r}"
        )


def check_schedule_delay(delay: float) -> None:
    if isinstance(delay, bool) or not isfinite(delay) or delay < 0 or delay > MAXIMUM_TIME_LIMIT:
        raise ValueError(
            f"Job schedule delay has to be finite, not below 0 and at most"
            f" {MAXIMUM_TIME_LIMIT}: {delay!r}"
        )


def check_page_limit(limit: int) -> None:
    if isinstance(limit, bool) or not MINIMUM_PAGE_LIMIT <= limit <= MAXIMUM_PAGE_LIMIT:
        raise ValueError(
            f"Job query limit has to be between {MINIMUM_PAGE_LIMIT}"
            f" and {MAXIMUM_PAGE_LIMIT}: {limit!r}"
        )
