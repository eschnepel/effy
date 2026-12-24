"""Moved from ``test_battery_bands.py``."""

from __future__ import annotations
from datetime import datetime, timedelta, timezone

__all__ = ["T0", "WALK", "minute", "when"]

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)


def when(i: int) -> datetime:
    return T0 + SLOT * i


def minute(m: float) -> datetime:
    return T0 + timedelta(minutes=m)


# A walk of the state of charge up and down through the bands, one value per slot.
WALK = [20, 35, 55, 75, 90, 70, 50, 30, 15, 30, 50, 70, 90, 65, 45, 25, 10, 30, 55, 80, 60, 35]
WALK += [15, 40, 65, 85, 60, 30, 12, 10, 10, 20, 45, 80, 55, 25, 12, 30, 60, 88, 62, 33, 14, 40]
