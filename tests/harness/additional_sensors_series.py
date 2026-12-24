"""Moved from ``test_additional_sensors_series.py``."""

from __future__ import annotations
from datetime import timedelta
from typing import Any
import pytest
from tests.harness.history_recent_equivalence import (
    _energy_world,
    _history,
    _install,
    _screenshot_readings,
    _SensorStateClass,
    _ts,
    _World,
)

__all__ = ["GRID", "OUT", "POWER", "PV", "_compute", "_slots", "_world"]
PV = "sensor.pv_a"
OUT = "sensor.bms_charge"
GRID = "sensor.house_grid_import"  # an energy counter of 10 Wh resolution, idle for hours
POWER = "sensor.house_power"  # a power sensor with gaps
START, END = _ts(9, 0), _ts(13, 0)

# 10 Wh steps (the counter reads Wh), then nothing for the rest of the day: the idle stretch
# is an explicit 0 (ADR-013)
_GRID_READINGS = [
    (_ts(9, 0), "100.0"),
    (_ts(9, 10), "110.0"),
    (_ts(9, 52), "120.0"),
    (_ts(10, 20), "130.0"),
]
_OUT_READINGS = [(_ts(7, 0), "1.00"), (_ts(9, 40), "1.01")] + [
    (_ts(10, 0) + timedelta(minutes=8 * i), f"{1.01 + 0.01 * (i + 1):.2f}") for i in range(22)
]


def _slots(first: int, count: int) -> list[Any]:
    return [_ts(9, 0) + timedelta(minutes=5 * (first + i)) for i in range(count)]


def _power_means() -> dict[Any, float]:
    """Means for every slot from 09:00 to 13:00 except a gap of 2 slots and one of 3 slots."""
    gap_two, gap_three = set(_slots(6, 2)), set(_slots(20, 3))
    return {
        slot: 100.0 + 5.0 * index
        for index, slot in enumerate(_slots(0, 48))
        if slot not in gap_two | gap_three
    }


def _world(*, with_inputs: bool = True) -> _World:
    world = _energy_world(**{GRID: _GRID_READINGS})
    if with_inputs:
        world.energy[PV] = _screenshot_readings()
        world.energy[OUT] = _OUT_READINGS
        for eid in (PV, OUT):
            world.units[eid] = "kWh"
            world.state_classes[eid] = _SensorStateClass.TOTAL_INCREASING
    world.units[GRID] = "Wh"
    world.units[POWER] = "W"
    world.state_classes[POWER] = _SensorStateClass.MEASUREMENT
    world.power_means[POWER] = _power_means()
    return world


async def _compute(
    monkeypatch: pytest.MonkeyPatch, world: _World, options: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    _install(monkeypatch, world)
    return await _history._compute_effective_slots(object(), options, START, END)  # type: ignore[no-any-return]
