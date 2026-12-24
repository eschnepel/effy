"""Moved from ``test_standby_glue.py``."""

from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any
from tests.harness.history_recent_equivalence import (
    _energy_world,
    _history,
    _options,
    _World,
)
from tests.harness.standby import T0

__all__ = ["BMS", "DrainState", "FIRST", "LAST", "OUT", "PV", "SLOT", "_cycles", "_opts", "_world"]

SLOT = timedelta(minutes=5)
BMS = "sensor.bms_discharge"
PV = "sensor.pv"
OUT = "sensor.grid_out"
DrainState = _history.DrainState


def _world(
    *,
    discharge: list[tuple[datetime, str]],
    pv: list[tuple[datetime, str]] | None = None,
    out: list[tuple[datetime, str]] | None = None,
) -> _World:
    return _energy_world(
        **{
            BMS: discharge,
            PV: pv or [(T0, "100.00")],
            OUT: out or [(T0, "50.00")],
        }
    )


def _opts(*, bms: bool = True) -> dict[str, Any]:
    return _options([PV], [OUT], [BMS] if bms else None)


async def _cycles(
    world: _World,
    options: dict[str, Any],
    first: datetime,
    last: datetime,
    *,
    state: Any = None,
    standby: bool = True,
) -> Any:
    """Recent recalculation then standby update every 5 minutes at HH:MM:05, as
    the coordinator's slot job does, under one reading cache."""
    cache: dict[str, tuple[datetime, str]] = {}
    previous: datetime | None = None
    state = DrainState() if state is None else state
    now = first
    while now <= last:
        await _history.async_recalculate_recent(
            object(),
            options,
            now,
            energy_reading_cache=cache,
            trigger_since=_history.recent_trigger_since(previous, now),
        )
        previous = now
        if standby:
            state = await _history.async_update_standby(object(), options, state, now)
        now += SLOT
    return state


FIRST = T0 + timedelta(minutes=10, seconds=5)
LAST = T0 + timedelta(hours=8, seconds=5)
