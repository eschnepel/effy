"""Moved from ``test_offset_scoring.py``."""

from __future__ import annotations
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from tests.harness.loader import load

__all__ = ["OffsetScoreSlot", "SLOT", "T0", "_calculation", "_days"]

_calculation: Any = load("effy_calculation_offset_scoring", "calculation")
OffsetScoreSlot = _calculation.OffsetScoreSlot

UTC = timezone.utc
SLOT = timedelta(minutes=5)
T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def _days(
    days: int,
    *,
    noise: float = 10.0,
    leak_share: float = 0.5,
    seed: int = 3,
) -> list[Any]:
    """A site with one PV string whose noise toggles between 0 W and 17 W (slot means between
    4 W and ``noise`` + 4 W, maximum 17 W) and a real PV flow that charges the battery. A
    day has 20 noise-only silent slots, 20 slots with PV flow and 4 slots with grid import."""
    rng = random.Random(seed)
    slots: list[Any] = []
    for day in range(days):
        for k in range(44):
            start = T0 + timedelta(days=day) + k * SLOT
            if k < 20:  # noise only: nothing flows, the standby is the only load
                mean = 4.0 + rng.random() * noise
                slots.append(OffsetScoreSlot(start, True, {}, {"pv": mean}, {"pv": 17.0}, {}, 2.0))
            elif k < 40:  # real PV
                power = 60.0 + rng.random() * 200.0
                mean = power + 8.0
                charge = (power - 2.0) * 0.95
                slots.append(
                    OffsetScoreSlot(
                        start, False, {}, {"pv": mean}, {"pv": mean + 5}, {"c": charge}, 2.0
                    )
                )
            else:  # grid import, no PV
                slots.append(
                    OffsetScoreSlot(start, False, {"grid": 100.0}, {}, {}, {"c": 90.0}, 2.0)
                )
    return slots
