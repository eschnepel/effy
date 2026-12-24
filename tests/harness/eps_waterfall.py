"""Moved from ``test_eps_waterfall.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from tests.harness.history_recent_equivalence import (
    _SensorStateClass,
    _ts,
    _World,
)

__all__ = ["END", "SLOT", "SLOTS", "START", "_add_power"]

START = _ts(10, 0, day=10)
END = _ts(12, 0, day=10)
SLOT = timedelta(minutes=5)
SLOTS = [START + SLOT * i for i in range(24)]  # every 5-minute slot of [START, END)


def _add_power(world: _World, eid: str, rows: dict[datetime, float]) -> None:
    world.units[eid] = "W"
    world.state_classes[eid] = _SensorStateClass.MEASUREMENT
    world.power_means[eid] = dict(rows)
