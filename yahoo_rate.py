"""Adaptive limits driven by complete, independent Yahoo observations."""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Rate:
    size: int = 8
    failures: int = 0
    next_check: datetime | None = None


def feedback(rate, now, expected, confirmed, *, limited=False, retry_after=0):
    if now.utcoffset() is None or expected < 1 or not 0 <= confirmed <= expected or retry_after < 0:
        raise ValueError("Invalid Yahoo rate observation")
    if confirmed == expected and not limited:
        return Rate(min(500, rate.size + max(1, rate.size // 4)), 0,
                    now + timedelta(seconds=max(30, retry_after)))
    failures = min(6, rate.failures + 1)
    delay = min(3600, 120 * (2 ** (failures - 1)))
    return Rate(max(1, min(rate.size, expected) // 2), failures,
                now + timedelta(seconds=max(delay, retry_after)))


def server_throughput(started, checked, confirmed):
    elapsed = (checked - started).total_seconds()
    if elapsed <= 0 or confirmed < 0:
        raise ValueError("Invalid Yahoo server measurement")
    return round(confirmed * 60 / elapsed, 3)
